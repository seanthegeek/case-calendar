"""The one-time backfill of deadlines.filed_entry_ids (case_calendar/filing_backfill.py).

Rows written before the column existed get the filing the audited
heuristics credit (plus the due date it met) or [], once, when
``Store._migrate`` adds the columns. Nothing guesses at read time after
that, so a later MARK_FILED can't move a guess.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from case_calendar import summary
from case_calendar.store import Store
from case_calendar.sync import CaseConfig, CaseSyncer

from .conftest import FakeCourtListener, must

DUE = "2026-01-06T21:00:00+00:00"


def _seed(store: Store) -> None:
    store.upsert_docket_meta(
        1,
        {
            "docket_number": "1:25-cr-1",
            "court_id": "dcd",
            "case_name": "United States v. Vong",
        },
    )
    for eid, desc, date in (
        (1, "ORDER: government response due 1/6/2026", "2026-01-01"),
        (2, "RESPONSE in Opposition by USA as to Minh Vong re 14 MOTION", "2026-01-05"),
        (
            3,
            "Minute Order for proceedings held before Magistrate Judge X",
            "2026-01-05",
        ),
    ):
        store.mark_entry(
            1,
            eid,
            f"{date}T00:00:00+00:00",
            f"fp{eid}",
            date_filed=date,
            entry_number=eid,
            description=desc,
        )

    def row(key, **over):
        base = {
            "case_id": "c",
            "deadline_key": key,
            "title": key,
            "due_at_utc": DUE,
            "timezone": "America/New_York",
            "status": "met",
            "significance": "major",
            "docket_id": 1,
            "source_entry_ids": [1, 2],
        }
        base.update(over)
        store.upsert_deadline(base)

    row("govt-response")  # accepted: the government's response, on time
    row("govt-reply", source_entry_ids=[1, 3])  # last source a court order
    row("govt-memo", status="pending")  # not met
    row("govt-minor", significance="minor")  # minor
    row("govt-single", source_entry_ids=[2])  # lone source
    store.conn.commit()


def _old_schema_store(tmp_path, *, drop_columns: bool):
    """A store whose deadline rows predate the column: either the columns
    are missing (a store from main) or present but NULL (a store that ran
    this branch's earlier commits)."""
    path = tmp_path / "old.sqlite"
    s = Store(path)
    _seed(s)
    if drop_columns:
        s.conn.execute("ALTER TABLE deadlines DROP COLUMN filed_entry_ids")
        s.conn.execute("ALTER TABLE deadlines DROP COLUMN filed_for_due_at_utc")
    else:
        s.conn.execute(
            "UPDATE deadlines SET filed_entry_ids=NULL, filed_for_due_at_utc=NULL"
        )
    s.conn.commit()
    s.close()
    return path


def _values(path):
    c = sqlite3.connect(path)
    out = {
        k: (json.loads(f) if f is not None else None, d)
        for k, f, d in c.execute(
            "SELECT deadline_key, filed_entry_ids, filed_for_due_at_utc FROM deadlines"
        )
    }
    c.close()
    return out


EXPECTED = {
    "govt-response": ([2], DUE),
    "govt-reply": ([], None),
    "govt-memo": ([], None),
    "govt-minor": ([], None),
    "govt-single": ([], None),
}


def test_migration_writes_exactly_the_audited_accepts(tmp_path):
    path = _old_schema_store(tmp_path, drop_columns=True)
    Store(path).close()
    assert _values(path) == EXPECTED


def test_store_from_earlier_branch_commits_is_backfilled(tmp_path):
    path = _old_schema_store(tmp_path, drop_columns=False)
    Store(path).close()
    assert _values(path) == EXPECTED


def test_backfill_is_idempotent_and_touches_only_null_rows(tmp_path):
    path = _old_schema_store(tmp_path, drop_columns=True)
    Store(path).close()
    # A later recording changes a row; reopening must not redo the guess.
    s = Store(path)
    s.conn.execute(
        "UPDATE deadlines SET filed_entry_ids='[1]' WHERE deadline_key='govt-reply'"
    )
    s.conn.commit()
    s.close()
    Store(path).close()
    values = _values(path)
    assert values["govt-reply"] == ([1], None)
    assert values["govt-response"] == ([2], DUE)


def test_a_rejected_mark_filed_after_migration_cannot_move_the_filing(tmp_path):
    # Before the freeze, the guess was read from "the last source entry" at
    # summary time, so a party_filing=false MARK_FILED — which still appends
    # to source_entry_ids — moved it to the entry the model had rejected.
    path = _old_schema_store(tmp_path, drop_columns=True)
    s = Store(path)
    for eid, desc in (
        (
            4,
            "QC NOTICE: 14 Motion for Speedy Trial filed by USA was filed incorrectly. "
            "**The motion has not been signed by counsel. Please refile with "
            "counsel's signature. It has been noted as FILED IN ERROR, and the "
            "document link has been disabled. (kk5s, Deputy Clerk)",
        ),
        (
            5,
            "ORDER granting 14 MOTION; the government's response 2 is accepted as "
            "timely. Signed by Judge X.",
        ),
    ):
        s.mark_entry(
            1,
            eid,
            "2026-01-06T00:00:00+00:00",
            f"fp{eid}",
            date_filed="2026-01-06",
            entry_number=eid,
            description=desc,
        )
        entry = {
            "id": eid,
            "description": desc,
            "date_filed": "2026-01-06",
            "entry_number": eid,
            "recap_documents": [],
        }
        CaseSyncer(FakeCourtListener(dockets={}), s)._apply_deadline_action(
            CaseConfig(case_id="c", name="X", dockets=[1], calendar="x"),
            1,
            "America/New_York",
            entry,
            {
                "type": "MARK_FILED",
                "deadline_key": "govt-response",
                "party_filing": False,
            },
        )
        d = must(s.get_deadline("c", "govt-response"))
        assert eid in d["source_entry_ids"]
        assert d["filed_entry_ids"] == [2]
        rows, entries = summary._deadline_filings(s, [d], [1], [])
        assert [e["id"] for e in entries] == [2]
        assert rows[0]["filed_on"] == "2026-01-05"
    s.close()


def test_no_lazy_import_without_null_rows(tmp_path, monkeypatch):
    # A store with no NULL rows doesn't load the backfill at all.
    import case_calendar.filing_backfill as fb

    path = tmp_path / "new.sqlite"
    Store(path).close()
    called = []
    monkeypatch.setattr(fb, "backfill_filed_entry_ids", lambda s: called.append(s))
    Store(path).close()
    assert called == []


def test_backfill_with_no_null_rows_does_nothing(tmp_path):
    from case_calendar.filing_backfill import backfill_filed_entry_ids

    s = Store(tmp_path / "s.sqlite")
    assert backfill_filed_entry_ids(s) == 0
    s.close()


@pytest.mark.parametrize(
    "bad",
    [
        "5",  # not a list
        '{"a": 1, "b": 2}',  # an object
        "[1, 1e999]",  # json reads 1e999 as infinity
        "[1, 99999999999999999999]",  # too big for an SQLite INTEGER
        '["x", 2]',  # a non-number item
        "[1, [2]]",
        '"ab"',
        "null",
        "not json",
    ],
)
def test_one_malformed_row_cannot_stop_the_store_opening(tmp_path, bad):
    # The backfill runs while the store opens; an exception there rolled the
    # migration back and failed every later open — every command stopped.
    path = tmp_path / "s.sqlite"
    s = Store(path)
    _seed(s)
    s.upsert_deadline(
        {
            "case_id": "c",
            "deadline_key": "govt-bad",
            "title": "bad",
            "due_at_utc": DUE,
            "timezone": "America/New_York",
            "status": "met",
            "significance": "major",
            "docket_id": 1,
            "source_entry_ids": [1, 2],
        }
    )
    s.conn.execute(
        "UPDATE deadlines SET filed_entry_ids=NULL, filed_for_due_at_utc=NULL"
    )
    s.conn.execute(
        "UPDATE deadlines SET source_entry_ids=? WHERE deadline_key='govt-bad'", (bad,)
    )
    s.conn.commit()
    s.close()
    s = Store(path)  # must not raise
    values = _values(path)
    assert values["govt-bad"] == ([], None)
    assert values["govt-response"] == ([2], DUE)  # the other rows still get theirs
    # The read paths cope with the same value.
    d = must(s.get_deadline("c", "govt-bad"))
    assert all(isinstance(i, int) and i > 0 for i in d["source_entry_ids"])
    assert s.is_deadline_filing_entry("c", 2) is True
    summary._deadline_filings(s, s.get_deadlines("c"), [1], [])
    s.close()


def test_malformed_filed_entry_ids_reads_as_ids_it_can_trust(tmp_path):
    s = Store(tmp_path / "s.sqlite")
    _seed(s)
    s.conn.execute(
        "UPDATE deadlines SET filed_entry_ids='[2, 1e999, \"x\", -4]', "
        "filed_for_due_at_utc=due_at_utc WHERE deadline_key='govt-response'"
    )
    d = must(s.get_deadline("c", "govt-response"))
    assert d["filed_entry_ids"] == [2]
    rows, entries = summary._deadline_filings(s, [d], [1], [])
    assert [e["id"] for e in entries] == [2]
    s.close()


def test_backfill_skips_a_row_another_process_filled_in(tmp_path, monkeypatch):
    # Two processes opening the same old store: if the other one records a
    # filing between this one's SELECT and UPDATE, this one must not
    # overwrite it.
    import case_calendar.filing_backfill as fb

    path = _old_schema_store(tmp_path, drop_columns=False)
    real = fb.guess_filing
    raced: list[str] = []

    def racing(store, d):
        if not raced:
            raced.append(d["deadline_key"])
            other = sqlite3.connect(path)
            other.execute(
                "UPDATE deadlines SET filed_entry_ids='[777]', "
                "filed_for_due_at_utc=due_at_utc WHERE deadline_key='govt-memo'"
            )
            other.commit()
            other.close()
        return real(store, d)

    monkeypatch.setattr(fb, "guess_filing", racing)
    s = Store(path)
    s.close()
    values = _values(path)
    assert values["govt-memo"] == ([777], DUE)
    assert values["govt-response"] == ([2], DUE)


# Hand-edited values the guess can't use. Each is applied to ONE row; that
# row must get [] while the store still opens and the other rows keep their
# filings. The last field says whether reading the row raises (the backfill
# isolates the row and logs a WARNING) or the value is simply read as
# "nothing usable" (no WARNING): a deeply nested list decodes to no ids, and
# an integer or out-of-range due date reads as no date.
_UNREADABLE_ROW_EDITS = [
    ("source_entry_ids deeply nested", "source_entry_ids", "[" * 100000, False),
    ("due_at_utc year 1", "due_at_utc", "0001-01-01T00:00:00+00:00", False),
    (
        "due_at_utc year 9999 east of UTC",
        "due_at_utc",
        "9999-12-31T23:59:59+00:00",
        False,
    ),
    ("docket_id text", "docket_id", "abc", True),
    ("title blob", "title", b"x", True),
    ("due_at_utc int", "due_at_utc", 5, False),
]


@pytest.mark.parametrize(
    "label,column,value,raises",
    _UNREADABLE_ROW_EDITS,
    ids=[e[0] for e in _UNREADABLE_ROW_EDITS],
)
def test_unreadable_row_gets_empty_list(tmp_path, caplog, label, column, value, raises):
    import logging

    path = tmp_path / "s.sqlite"
    s = Store(path)
    _seed(s)
    # A second row like govt-response; only this one gets broken.
    s.upsert_deadline(
        dict(must(s.get_deadline("c", "govt-response")), deadline_key="govt-bad")
    )
    s.conn.execute(
        "UPDATE deadlines SET filed_entry_ids=NULL, filed_for_due_at_utc=NULL"
    )
    s.conn.commit()
    s.close()
    c = sqlite3.connect(path)
    extra = ", timezone='Asia/Tokyo'" if "9999" in label else ""
    c.execute(
        f"UPDATE deadlines SET {column}=?{extra} WHERE deadline_key='govt-bad'",
        (value,),
    )
    c.commit()
    c.close()
    with caplog.at_level(logging.WARNING, logger="case_calendar.filing_backfill"):
        Store(path).close()  # must not raise
    values = _values(path)
    assert values["govt-bad"] == ([], None)
    assert values["govt-response"] == ([2], DUE)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    warned = any("key='govt-bad'" in w and "recording no filing" in w for w in warnings)
    assert warned is raises


@pytest.mark.parametrize(
    "table,column,value",
    [
        ("entries", "description", b"RESPONSE in Opposition by USA"),
        ("dockets", "case_name", b"A v. B"),
    ],
)
def test_unreadable_entry_or_docket_value_isolated_too(
    tmp_path, caplog, table, column, value
):
    import logging

    path = _old_schema_store(tmp_path, drop_columns=False)
    c = sqlite3.connect(path)
    c.execute(f"UPDATE {table} SET {column}=?", (value,))
    c.commit()
    c.close()
    with caplog.at_level(logging.WARNING, logger="case_calendar.filing_backfill"):
        Store(path).close()
    assert all(v == ([], None) for v in _values(path).values())
    assert any("recording no filing" in r.message for r in caplog.records)


def test_decoder_survives_a_deeply_nested_value():
    from case_calendar.store import _decode_source_entry_ids

    assert _decode_source_entry_ids("[" * 100000) == []


def test_upsert_filters_filed_entry_ids_on_write(tmp_path):
    s = Store(tmp_path / "s.sqlite")
    _seed(s)
    row = must(s.get_deadline("c", "govt-response"))
    s.upsert_deadline(
        dict(row, filed_entry_ids=[2, "x", True, -1, 2**70], filed_for_due_at_utc=DUE)
    )
    raw = s.conn.execute(
        "SELECT filed_entry_ids FROM deadlines WHERE deadline_key='govt-response'"
    ).fetchone()[0]
    assert json.loads(raw) == [2]
    s.close()


def test_backfill_log_counts_only_rows_it_wrote(tmp_path, monkeypatch, caplog):
    # Another process fills a row between the backfill's read and its write:
    # that row is neither credited nor "set to []" by this process.
    import logging

    import case_calendar.filing_backfill as fb

    path = _old_schema_store(tmp_path, drop_columns=False)
    real = fb.guess_filing

    def racing(store, d):
        store.conn.execute(
            "UPDATE deadlines SET filed_entry_ids='[77]' WHERE deadline_key='govt-memo'"
        )
        return real(store, d)

    monkeypatch.setattr(fb, "guess_filing", racing)
    with caplog.at_level(logging.INFO, logger="case_calendar.filing_backfill"):
        Store(path).close()
    (line,) = [
        r.message for r in caplog.records if "filed_entry_ids backfill:" in r.message
    ]
    assert line == (
        "filed_entry_ids backfill: 5 deadline row(s) had no value; 1 given the filing "
        "the audited heuristics credit, 3 set to [], 1 already filled in by another "
        "process, 0 deleted by another process"
    )


def test_row_deleted_mid_backfill_is_skipped_not_reported_as_a_failure(
    tmp_path, monkeypatch, caplog
):
    # Another process deletes a row after the backfill read its rowid but
    # before it read the row: that is not a read failure (no WARNING) and not
    # "filled in by another process" — it is counted as deleted, and every
    # remaining row is still back-filled.
    import logging

    import case_calendar.filing_backfill as fb

    path = _old_schema_store(tmp_path, drop_columns=False)
    real = fb.guess_filing
    deleted: list[str] = []

    def deleting(store, d):
        if not deleted:
            (rowid, key) = store.conn.execute(
                "SELECT rowid, deadline_key FROM deadlines "
                "WHERE filed_entry_ids IS NULL AND deadline_key != ? "
                "ORDER BY rowid DESC LIMIT 1",
                (d["deadline_key"],),
            ).fetchone()
            store.conn.execute("DELETE FROM deadlines WHERE rowid=?", (rowid,))
            deleted.append(key)
        return real(store, d)

    monkeypatch.setattr(fb, "guess_filing", deleting)
    with caplog.at_level(logging.INFO, logger="case_calendar.filing_backfill"):
        Store(path).close()
    assert len(deleted) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    (line,) = [
        r.message for r in caplog.records if "filed_entry_ids backfill:" in r.message
    ]
    assert line.endswith(
        "0 already filled in by another process, 1 deleted by another process"
    )
    values = _values(path)
    assert deleted[0] not in values
    assert all(v != (None, None) for v in values.values())
    assert values == {k: v for k, v in EXPECTED.items() if k != deleted[0]}


def test_database_error_reading_one_row_gives_that_row_empty_list(
    tmp_path, monkeypatch, caplog
):
    # An OperationalError while reading a row's data is treated like any
    # other read failure: that row gets [] and a WARNING, the store opens,
    # and the other rows are credited. Leaving the row NULL to retry would
    # let a later open guess it from a source list that may have moved.
    import logging

    path = _old_schema_store(tmp_path, drop_columns=False)
    real = Store.get_docket_meta
    calls: list[int] = []

    def locked_once(self, *a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *a, **k)

    # govt-response is the first row read; fail its read only.
    with monkeypatch.context() as m:
        m.setattr(Store, "get_docket_meta", locked_once)
        with caplog.at_level(logging.WARNING, logger="case_calendar.filing_backfill"):
            Store(path).close()
    values = _values(path)
    assert values["govt-response"] == ([], None)
    assert all(v[0] == [] for v in values.values())
    assert any(
        "key='govt-response'" in r.message and "OperationalError" in r.message
        for r in caplog.records
    )


def test_undecodable_text_gives_that_row_empty_list(tmp_path, caplog):
    # Invalid UTF-8 in a TEXT column makes SQLite raise OperationalError on
    # fetch ("Could not decode to UTF-8"). Before, that error aborted every
    # open and left every row NULL; now only that row is affected.
    import logging

    path = tmp_path / "s.sqlite"
    s = Store(path)
    _seed(s)
    s.upsert_deadline(
        dict(must(s.get_deadline("c", "govt-response")), deadline_key="govt-bad")
    )
    # govt-bad's last source is a different entry whose text can't decode.
    s.mark_entry(
        1,
        9,
        "2026-01-05T00:00:00+00:00",
        "fp9",
        date_filed="2026-01-05",
        entry_number=9,
        description="placeholder",
    )
    s.conn.execute(
        "UPDATE deadlines SET source_entry_ids='[1, 9]' WHERE deadline_key='govt-bad'"
    )
    s.conn.execute(
        "UPDATE entries SET description = CAST(x'ff' AS TEXT) WHERE entry_id=9"
    )
    s.conn.execute(
        "UPDATE deadlines SET filed_entry_ids=NULL, filed_for_due_at_utc=NULL"
    )
    s.conn.commit()
    s.close()
    with caplog.at_level(logging.WARNING, logger="case_calendar.filing_backfill"):
        Store(path).close()  # must not raise
    values = _values(path)
    assert values["govt-bad"] == ([], None)
    assert values["govt-response"] == ([2], DUE)
    assert any(
        "key='govt-bad'" in r.message and "OperationalError" in r.message
        for r in caplog.records
    )


def test_undecodable_deadline_row_itself_fails_alone(tmp_path, caplog):
    # Even a deadline row whose own columns can't be fetched is isolated
    # (the backfill reads each row by rowid inside its own try).
    import logging

    path = _old_schema_store(tmp_path, drop_columns=False)
    c = sqlite3.connect(path)
    c.execute(
        "UPDATE deadlines SET title = CAST(x'ff' AS TEXT) WHERE deadline_key='govt-reply'"
    )
    c.commit()
    c.close()
    with caplog.at_level(logging.WARNING, logger="case_calendar.filing_backfill"):
        Store(path).close()
    values = _values(path)
    assert values["govt-reply"] == ([], None)
    assert values["govt-response"] == ([2], DUE)
    assert any("rowid=" in r.message for r in caplog.records)


def test_failure_writing_results_aborts_the_open_and_the_next_open_retries(
    tmp_path, monkeypatch
):
    # A failure outside the per-row read — here the UPDATE that writes the
    # answer — is not a row's bad data: the open fails, its migration rolls
    # back (rows stay NULL), its connection is closed, and a later open
    # credits the rows.
    import case_calendar.filing_backfill as fb

    path = _old_schema_store(tmp_path, drop_columns=False)
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    class FailingUpdates:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *a):
            if sql.startswith("UPDATE deadlines SET filed_entry_ids"):
                raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    real_backfill = fb.backfill_filed_entry_ids

    def backfill_with_failing_writes(store):
        conn = store.conn
        store.conn = FailingUpdates(conn)
        try:
            return real_backfill(store)
        finally:
            store.conn = conn

    def recording_connect(*a, **k):
        conn = real_connect(*a, **k)
        opened.append(conn)
        return conn

    with monkeypatch.context() as m:
        m.setattr(fb, "backfill_filed_entry_ids", backfill_with_failing_writes)
        m.setattr(sqlite3, "connect", recording_connect)
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            Store(path)
    # The failed open closed its own connection rather than leaking it.
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened[0].execute("SELECT 1")
    values = _values(path)
    assert all(v == (None, None) for v in values.values())
    Store(path).close()
    assert _values(path) == EXPECTED


def test_a_file_that_is_not_a_database_fails_without_leaking(tmp_path, recwarn):
    # The PRAGMAs run inside the open's try too, so a garbage file raises
    # DatabaseError with the connection already closed — no ResourceWarning.
    import gc
    import warnings

    path = tmp_path / "garbage.sqlite"
    path.write_bytes(b"not a database" * 100)
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*a, **k):
        conn = real_connect(*a, **k)
        opened.append(conn)
        return conn

    warnings.simplefilter("always", ResourceWarning)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sqlite3, "connect", recording_connect)
        with pytest.raises(sqlite3.DatabaseError, match="not a database"):
            Store(path)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened[0].execute("SELECT 1")
    opened.clear()
    gc.collect()
    assert not [w for w in recwarn if issubclass(w.category, ResourceWarning)]


def test_backfill_rejects_a_guess_dated_before_the_deadline_was_set(tmp_path):
    # The backfill's own check, read from the column it writes: the last
    # source (01-05) predates the first source, the setting order (01-10).
    path = tmp_path / "s.sqlite"
    s = Store(path)
    s.upsert_docket_meta(
        1,
        {
            "docket_number": "1:25-cr-1",
            "court_id": "dcd",
            "case_name": "United States v. Vong",
        },
    )
    for eid, desc, date in (
        (1, "ORDER setting a response deadline", "2026-01-10"),
        (2, "RESPONSE in Opposition by USA as to Minh Vong", "2026-01-05"),
    ):
        s.mark_entry(
            1,
            eid,
            f"{date}T00:00:00+00:00",
            f"fp{eid}",
            date_filed=date,
            entry_number=eid,
            description=desc,
        )
    s.upsert_deadline(
        {
            "case_id": "c",
            "deadline_key": "govt-response",
            "title": "Government's response",
            "due_at_utc": "2026-01-20T21:00:00+00:00",
            "timezone": "America/New_York",
            "status": "met",
            "significance": "major",
            "docket_id": 1,
            "source_entry_ids": [1, 2],
        }
    )
    s.conn.execute(
        "UPDATE deadlines SET filed_entry_ids=NULL, filed_for_due_at_utc=NULL"
    )
    s.conn.commit()
    s.close()
    Store(path).close()
    assert _values(path)["govt-response"] == ([], None)


def test_unreadable_timezone_is_read_in_utc(tmp_path, caplog):
    # A BLOB timezone isn't an unreadable row: deadline_dates.stored_timezone
    # reads any unusable timezone as UTC, so the row is judged (and here
    # credited) like any other, with no warning.
    import logging

    path = tmp_path / "s.sqlite"
    s = Store(path)
    _seed(s)
    s.conn.execute(
        "UPDATE deadlines SET timezone=?, filed_entry_ids=NULL, filed_for_due_at_utc=NULL "
        "WHERE deadline_key='govt-response'",
        (b"\xff",),
    )
    s.conn.commit()
    s.close()
    with caplog.at_level(logging.WARNING, logger="case_calendar.filing_backfill"):
        Store(path).close()
    assert _values(path)["govt-response"] == ([2], DUE)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
