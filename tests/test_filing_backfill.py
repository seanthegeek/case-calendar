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
    # The backfill runs inside Store.__init__; an exception there rolled the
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
