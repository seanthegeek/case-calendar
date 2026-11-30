"""Tests for case_calendar.deadline_decider: the filing-order rule, the
stored ``decided_by`` format, and the one-time backfill run when a store
from before the column is opened."""

from __future__ import annotations

import logging
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from case_calendar import store as store_mod
from case_calendar.deadline_decider import (
    Decider,
    EntryFilingOrder,
    filed_later,
    format_decider,
    normalize_decider,
    order_against,
    parse_decider,
    same_logical_entry,
)
from case_calendar.store import Store

# --- filed_later ---


def _order(
    date_filed: Any = "2026-01-02",
    entry_number: Any = 5,
    docket_id: int = 1,
    docket_number: str | None = "1:25-cr-00001",
    court_id: str | None = "mad",
) -> EntryFilingOrder:
    return EntryFilingOrder(
        docket_id=docket_id,
        entry_number=entry_number,
        date_filed=date_filed,
        docket_number=docket_number,
        court_id=court_id,
    )


class TestFiledLater:
    @pytest.mark.parametrize(
        ("a", "b", "expected"),
        [
            # A later filing date decides, whatever the entry numbers say
            # (and across dockets and courts).
            (_order("2026-01-03", 1), _order("2026-01-02", 9), True),
            (_order("2026-01-02", 9), _order("2026-01-03", 1), False),
            (
                _order("2026-01-03", docket_id=2, court_id="nysd"),
                _order("2026-01-02"),
                True,
            ),
            # Same day, same docket id: the entry number decides.
            (_order(entry_number=6), _order(entry_number=5), True),
            (_order(entry_number=5), _order(entry_number=5), False),
            (_order(entry_number=5), _order(entry_number=6), False),
            # Same day, another CourtListener docket id for the same PACER
            # docket (same number and court): numbers are comparable.
            (_order(entry_number=6, docket_id=2), _order(entry_number=5), True),
            # Same day, a different PACER docket: not comparable.
            (
                _order(entry_number=6, docket_id=2, docket_number="1:25-cr-00002"),
                _order(entry_number=5),
                False,
            ),
            # Same day, docket details never cached on either side: the
            # matching (None, None) pair is not proof of one PACER docket.
            (
                _order(entry_number=6, docket_id=2, docket_number=None, court_id=None),
                _order(entry_number=5, docket_number=None, court_id=None),
                False,
            ),
            # Missing data is never "later".
            (_order(date_filed=None), _order("2020-01-01"), False),
            (_order("2030-01-01"), _order(date_filed=None), False),
            (_order(entry_number=None), _order(entry_number=5), False),
            (_order(entry_number=6), _order(entry_number=None), False),
            # A non-integer entry number (a hand-edited row) is missing.
            (_order(entry_number="7"), _order(entry_number=5), False),
            (_order(entry_number=True), _order(entry_number=0), False),
        ],
    )
    def test_filed_later(self, a, b, expected):
        assert filed_later(a, b) is expected

    def test_same_docket_number_in_another_court_is_not_one_pacer_docket(self):
        # Same docket number, same day, different CourtListener docket ids.
        # In different courts the numbers belong to different PACER
        # dockets, so neither order is known; in one court they are one
        # docket and #6 follows #5.
        a = _order(entry_number=6, docket_id=2, court_id="nysd")
        b = _order(entry_number=5, docket_id=1, court_id="mad")
        assert filed_later(a, b) is False
        assert filed_later(b, a) is False
        same_court = _order(entry_number=6, docket_id=2, court_id="mad")
        assert filed_later(same_court, b) is True

    def test_a_filing_time_after_the_day_is_ignored(self):
        # "2026-01-01T09:00..." is the same day as "2026-01-01", so the
        # entry numbers decide (comparing the raw strings would call the
        # timestamped #3 later than #9).
        timed = _order("2026-01-01T09:00:00-05:00", 3)
        plain = _order("2026-01-01", 9)
        assert filed_later(plain, timed) is True
        assert filed_later(timed, plain) is False

    @pytest.mark.parametrize("bad", ["Jan 1 2026", "", "2026-1-2", 20260102])
    def test_a_date_not_shaped_yyyy_mm_dd_is_missing(self, bad):
        assert filed_later(_order(bad), _order("2026-01-01")) is False
        assert filed_later(_order("2026-01-01"), _order(bad)) is False


class TestSameLogicalEntry:
    @pytest.mark.parametrize(
        ("a", "b", "expected"),
        [
            # One filing under two CourtListener docket ids of one PACER
            # docket (same number and court), or twice on one docket id.
            (_order(entry_number=7, docket_id=2), _order(entry_number=7), True),
            (_order(entry_number=7), _order(entry_number=7), True),
            # A time after the day does not matter.
            (_order("2026-01-02T09:00:00-05:00", 7), _order("2026-01-02", 7), True),
            # Another day: one docket id can reuse a number for a different
            # filing (gand 1:26-cr-00221, #1 on 2026-03-20 and 2026-05-21).
            (_order("2026-01-03", 7), _order("2026-01-02", 7), False),
            # Another number, another PACER docket, or another court.
            (_order(entry_number=8), _order(entry_number=7), False),
            (
                _order(entry_number=7, docket_id=2, docket_number="1:25-cr-00002"),
                _order(entry_number=7),
                False,
            ),
            (
                _order(entry_number=7, docket_id=2, court_id="nysd"),
                _order(entry_number=7),
                False,
            ),
            # Missing numbers or dates are never a match.
            (_order(entry_number=None), _order(entry_number=None), False),
            (_order(date_filed=None), _order(date_filed=None), False),
        ],
    )
    def test_same_logical_entry(self, a, b, expected):
        assert same_logical_entry(a, b) is expected
        assert same_logical_entry(b, a) is expected
        if expected:
            assert filed_later(a, b) is False
            assert filed_later(b, a) is False


# --- the stored format ---


class TestDeciderFormat:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("entry:1", Decider(entry_id=1)),
            ("entry:9223372036854775807", Decider(entry_id=2**63 - 1)),
            ("verify:2026-06-01", Decider(verify_on=date(2026, 6, 1))),
            ("unknown", Decider()),
            ("entry:0", Decider()),
            ("entry:-3", Decider()),
            ("entry:007", Decider()),
            ("entry:9223372036854775808", Decider()),
            ("entry:12345678901234567890", Decider()),
            ("verify:2026-02-30", Decider()),
            ("verify:2026-6-1", Decider()),
            (" entry:1", Decider()),
            ("entry:1\n", Decider()),
            ("garbage", Decider()),
            (None, Decider()),
            (5, Decider()),
            (b"entry:5", Decider()),
        ],
    )
    def test_parse(self, value, expected):
        assert parse_decider(value) == expected

    def test_format_round_trips(self):
        assert format_decider(entry_id=42) == "entry:42"
        assert format_decider(verify_on=date(2026, 6, 1)) == "verify:2026-06-01"
        assert format_decider() == "unknown"
        for text in ("entry:42", "verify:2026-06-01", "unknown"):
            assert normalize_decider(text) == text
        assert normalize_decider("entry:0") == "unknown"
        assert Decider().unknown and not Decider(entry_id=1).unknown


# --- order_against ---


class TestOrderAgainst:
    @staticmethod
    def _lookup(known: dict[int, EntryFilingOrder]):
        def lookup(ids):
            return {i: known[i] for i in ids if i in known}

        return lookup

    def test_entry_decider(self):
        lookup = self._lookup({10: _order("2026-01-05", 10)})
        dec = Decider(entry_id=10)
        assert order_against(10, _order("2020-01-01"), dec, lookup) == "same"
        assert order_against(3, _order("2026-01-04", 3), dec, lookup) == "earlier"
        assert order_against(11, _order("2026-01-06", 1), dec, lookup) == "later"
        # Same day, no entry number: cannot be ordered.
        assert order_against(12, _order("2026-01-05", None), dec, lookup) == (
            "unordered"
        )
        # The decider entry is no longer in the store.
        assert order_against(3, _order("2026-01-04"), Decider(entry_id=99), lookup) == (
            "unordered"
        )

    def test_verify_decider_compares_the_filing_day(self):
        lookup = self._lookup({})
        dec = Decider(verify_on=date(2026, 6, 1))
        assert order_against(1, _order("2026-05-31"), dec, lookup) == "earlier"
        assert order_against(1, _order("2026-06-01"), dec, lookup) == "unordered"
        assert order_against(1, _order("2026-06-02"), dec, lookup) == "later"
        assert order_against(1, _order(None), dec, lookup) == "unordered"
        assert order_against(1, _order("June 2"), dec, lookup) == "unordered"

    def test_a_copy_of_the_decider_is_the_same_entry(self):
        # Entry 10 is #10 on docket 1, filed 1/5; entry 20 is the same
        # filing listed under docket id 2 of the same PACER docket.
        lookup = self._lookup({10: _order("2026-01-05", 10)})
        dec = Decider(entry_id=10)
        copy = _order("2026-01-05", 10, docket_id=2)
        assert order_against(20, copy, dec, lookup) == "same"
        # The same number and day in another court is another filing.
        other_court = _order("2026-01-05", 10, docket_id=3, court_id="nysd")
        assert order_against(30, other_court, dec, lookup) == "unordered"
        # The same number on another day is another filing too.
        assert order_against(40, _order("2026-01-04", 10), dec, lookup) == "earlier"

    def test_unknown_decider_is_unordered(self):
        assert order_against(1, _order(), Decider(), self._lookup({})) == "unordered"


# --- the one-time backfill ---

_OLD_DEADLINES = """
CREATE TABLE deadlines (
    case_id TEXT NOT NULL,
    deadline_key TEXT NOT NULL,
    title TEXT NOT NULL,
    due_at_utc TEXT,
    timezone TEXT NOT NULL,
    notes TEXT,
    audit_notes TEXT,
    status TEXT NOT NULL,
    significance TEXT,
    deadline_type TEXT,
    gcal_event_id TEXT,
    m365_event_id TEXT,
    docket_id INTEGER,
    source_entry_ids TEXT NOT NULL,
    last_updated TEXT NOT NULL,
    PRIMARY KEY (case_id, deadline_key)
);
CREATE TABLE dockets (
    docket_id INTEGER PRIMARY KEY,
    date_modified TEXT,
    last_synced_at TEXT NOT NULL,
    court_id TEXT,
    docket_number TEXT
);
CREATE TABLE entries (
    docket_id INTEGER NOT NULL,
    entry_id INTEGER NOT NULL,
    date_modified TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    date_filed TEXT,
    entry_number INTEGER,
    PRIMARY KEY (docket_id, entry_id)
);
"""

_LAST_UPDATED = "2026-03-04T23:30:00-05:00"  # 2026-03-05 in UTC


def _old_store(path: Path, rows: list[dict[str, Any]]) -> None:
    """A database from before ``decided_by``, built with raw SQL.

    Dockets: 100 and 101 are one PACER docket in ``mad``; 300 shares the
    docket number but sits in ``nysd``. Entries (id: docket, day, number):
    11 (100, 1/1, #11), 12 (100, 1/3, #12), 13 (100, 1/2, #13),
    21 (100, 1/1, #21), 22 (101, 1/1, None), 31 (100, 1/1, #5),
    32 (300, 1/1, #6), and one filing listed twice, 41 (101, 1/5, #40) and
    42 (100, 1/5, #40), plus 43 (300, 1/5, #40) in the other court.
    """
    c = sqlite3.connect(path)
    c.executescript(_OLD_DEADLINES)
    for did, court in ((100, "mad"), (101, "mad"), (300, "nysd")):
        c.execute(
            "INSERT INTO dockets VALUES (?, NULL, 'x', ?, '1:25-cr-00001')",
            (did, court),
        )
    for eid, did, day, number in [
        (11, 100, "2026-01-01", 11),
        (12, 100, "2026-01-03", 12),
        (13, 100, "2026-01-02", 13),
        (21, 100, "2026-01-01", 21),
        (22, 101, "2026-01-01", None),
        (31, 100, "2026-01-01", 5),
        (32, 300, "2026-01-01", 6),
        (41, 101, "2026-01-05", 40),
        (42, 100, "2026-01-05", 40),
        (43, 300, "2026-01-05", 40),
    ]:
        c.execute(
            "INSERT INTO entries VALUES (?, ?, 'x', 'fp', 'x', ?, ?)",
            (did, eid, day, number),
        )
    for r in rows:
        c.execute(
            "INSERT INTO deadlines (case_id, deadline_key, title, timezone, "
            "status, audit_notes, docket_id, source_entry_ids, last_updated) "
            "VALUES ('c', ?, 't', 'America/New_York', 'pending', ?, ?, ?, ?)",
            (
                r["key"],
                r.get("audit"),
                r.get("docket_id", 100),
                r["sources"],
                r.get("last_updated", _LAST_UPDATED),
            ),
        )
    c.commit()
    c.close()


def _deciders(path: Path) -> dict[str, Any]:
    c = sqlite3.connect(path)
    try:
        return dict(c.execute("SELECT deadline_key, decided_by FROM deadlines"))
    finally:
        c.close()


_GOOD_ROWS = [
    {"key": "single", "sources": "[11]"},
    # Listed out of filing order: 12 (1/3) is filed after 11 and 13.
    {"key": "multi", "sources": "[12, 11, 13]"},
    # 21 (#21) and 22 (no number) share a day: neither is known to be last.
    {"key": "tie", "sources": "[21, 22]"},
    {
        "key": "verified",
        "sources": "[11, 12]",
        "audit": "[dedupe] merged\n\n[verify-pass] Extended per #14",
    },
    # Same docket number and day, but different courts: no order.
    {"key": "two-courts", "sources": "[31, 32]"},
    # One source is not in the entries table.
    {"key": "missing-entry", "sources": "[11, 999]"},
    {"key": "no-sources", "sources": "[]"},
    # A text docket_id is not read by the backfill.
    {"key": "text-docket", "sources": "[13]", "docket_id": "abc"},
    # The latest filing is listed under two docket ids of one PACER
    # docket: the lowest entry id is recorded, not the first listed.
    {"key": "mirror", "sources": "[11, 42, 41]"},
    # Same number and day, but another court: two filings, a real tie.
    {"key": "mirror-other-court", "sources": "[41, 43]"},
]

_GOOD_EXPECTED = {
    "single": "entry:11",
    "multi": "entry:12",
    "tie": "unknown",
    "verified": "verify:2026-03-05",
    "two-courts": "unknown",
    "missing-entry": "unknown",
    "no-sources": "unknown",
    "text-docket": "entry:13",
    "mirror": "entry:41",
    "mirror-other-court": "unknown",
}


class TestBackfill:
    def test_old_store_gets_one_value_per_row(self, tmp_path, caplog):
        path = tmp_path / "old.sqlite"
        _old_store(path, _GOOD_ROWS)
        with caplog.at_level(logging.INFO, logger="case_calendar.deadline_decider"):
            Store(path).close()
        assert _deciders(path) == _GOOD_EXPECTED
        assert [r.getMessage() for r in caplog.records] == [
            "decided_by backfill: 10 deadline row(s) had no value; 5 given a "
            "decider, 5 set to unknown, 0 already filled in by another "
            "process, 0 deleted by another process"
        ]

    def test_values_are_frozen_on_reopen(self, tmp_path):
        path = tmp_path / "old.sqlite"
        _old_store(path, _GOOD_ROWS)
        Store(path).close()
        c = sqlite3.connect(path)
        before = c.execute(
            "SELECT deadline_key, CAST(decided_by AS BLOB) FROM deadlines"
        ).fetchall()
        # The sources change after the backfill: a re-run would now pick
        # entry 12 for "single" and entry 13 for "tie".
        c.execute(
            "UPDATE deadlines SET source_entry_ids='[11, 12]' WHERE "
            "deadline_key='single'"
        )
        c.execute(
            "UPDATE deadlines SET source_entry_ids='[13]' WHERE deadline_key='tie'"
        )
        c.commit()
        c.close()
        Store(path).close()
        c = sqlite3.connect(path)
        after = c.execute(
            "SELECT deadline_key, CAST(decided_by AS BLOB) FROM deadlines"
        ).fetchall()
        c.close()
        assert after == before

    @pytest.mark.parametrize(
        "sources", ["{}", '"x"', "x", "[[[", "[true,-1,1e999]", '{"1": 2}']
    )
    def test_malformed_sources_give_unknown_and_other_rows_fill(
        self, tmp_path, sources
    ):
        path = tmp_path / "old.sqlite"
        _old_store(path, [*_GOOD_ROWS, {"key": "bad", "sources": sources}])
        Store(path).close()
        assert _deciders(path) == {**_GOOD_EXPECTED, "bad": "unknown"}

    def test_source_list_stored_as_a_blob_gives_unknown(self, tmp_path):
        path = tmp_path / "old.sqlite"
        _old_store(path, [{"key": "blob", "sources": b"[11]"}])
        Store(path).close()
        assert _deciders(path) == {"blob": "unknown"}

    def test_verify_row_with_a_timestamp_without_offset_reads_it_as_utc(self, tmp_path):
        path = tmp_path / "old.sqlite"
        row = {
            "key": "v",
            "sources": "[11]",
            "audit": "[verify-pass] Extended",
            "last_updated": "2026-03-05T23:30:00",
        }
        _old_store(path, [row])
        Store(path).close()
        assert _deciders(path) == {"v": "verify:2026-03-05"}

    def test_deep_nesting_gives_unknown(self, tmp_path):
        path = tmp_path / "old.sqlite"
        _old_store(path, [{"key": "deep", "sources": "[" * 100_000 + "]" * 100_000}])
        Store(path).close()
        assert _deciders(path) == {"deep": "unknown"}

    @pytest.mark.parametrize(
        ("column", "value"),
        [
            # Text SQLite cannot decode as UTF-8 raises on fetch.
            ("audit_notes", b"\xff\xfe"),
            # A verify row whose last_updated is not a timestamp.
            ("last_updated", "not a time"),
        ],
    )
    def test_unreadable_row_gives_unknown_and_a_warning(
        self, tmp_path, caplog, column, value
    ):
        path = tmp_path / "old.sqlite"
        bad = {
            "key": "bad",
            "sources": "[11]",
            "audit": "[verify-pass] x",
            "last_updated": "2026-01-01T00:00:00+00:00",
        }
        _old_store(path, [*_GOOD_ROWS, bad])
        c = sqlite3.connect(path)
        c.execute(
            f"UPDATE deadlines SET {column}=CAST(? AS TEXT) WHERE deadline_key='bad'",
            (value,),
        )
        c.commit()
        c.close()
        with caplog.at_level(logging.WARNING, logger="case_calendar.deadline_decider"):
            Store(path).close()
        assert _deciders(path) == {**_GOOD_EXPECTED, "bad": "unknown"}
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0].startswith("decided_by backfill: can't read deadline ")
        assert "recording it as unknown" in warnings[0]

    def test_null_row_written_later_is_filled_on_next_open(self, tmp_path):
        path = tmp_path / "old.sqlite"
        _old_store(path, _GOOD_ROWS)
        Store(path).close()
        c = sqlite3.connect(path)
        c.execute(
            "INSERT INTO deadlines (case_id, deadline_key, title, timezone, status, "
            "source_entry_ids, last_updated, decided_by) "
            "VALUES ('c', 'late', 't', 'UTC', 'pending', '[13]', 'x', NULL)"
        )
        c.commit()
        c.close()
        Store(path).close()
        assert _deciders(path) == {**_GOOD_EXPECTED, "late": "entry:13"}

    def test_fresh_store_has_no_rows_to_fill(self, tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger="case_calendar.deadline_decider"):
            Store(tmp_path / "new.sqlite").close()
        assert caplog.records == []

    def test_row_filled_or_deleted_meanwhile_is_counted_not_overwritten(
        self, tmp_path, caplog, monkeypatch
    ):
        # Simulate another process: between the rowid read and the per-row
        # reads, one row is filled in and one is deleted.
        path = tmp_path / "old.sqlite"
        _old_store(path, _GOOD_ROWS[:3])
        real = store_mod.backfill_decided_by

        def racing(s: Store) -> int:
            conn = s.conn
            done = False

            class Fetched:
                def __init__(self, rows):
                    self.rows = rows

                def fetchall(self):
                    return self.rows

            class Conn:
                """Passes every call through, and after the rowid read
                changes two rows the way another process would."""

                def execute(self, sql, *args):
                    nonlocal done
                    cur = conn.execute(sql, *args)
                    if sql.startswith("SELECT rowid") and not done:
                        done = True
                        rows = cur.fetchall()
                        conn.execute(
                            "UPDATE deadlines SET decided_by='entry:5' "
                            "WHERE deadline_key='single'"
                        )
                        conn.execute("DELETE FROM deadlines WHERE deadline_key='tie'")
                        return Fetched(rows)
                    return cur

            setattr(s, "conn", Conn())
            try:
                return real(s)
            finally:
                setattr(s, "conn", conn)

        monkeypatch.setattr(store_mod, "backfill_decided_by", racing)
        with caplog.at_level(logging.INFO, logger="case_calendar.deadline_decider"):
            Store(path).close()
        assert _deciders(path) == {"single": "entry:5", "multi": "entry:12"}
        assert [r.getMessage() for r in caplog.records] == [
            "decided_by backfill: 3 deadline row(s) had no value; 1 given a "
            "decider, 0 set to unknown, 1 already filled in by another "
            "process, 1 deleted by another process"
        ]

    def test_failed_open_rolls_back_closes_and_retries(self, tmp_path, monkeypatch):
        path = tmp_path / "old.sqlite"
        _old_store(path, _GOOD_ROWS)
        opened: list[sqlite3.Connection] = []
        real = store_mod.backfill_decided_by

        def failing(s: Store) -> int:
            opened.append(s.conn)
            real(s)
            raise RuntimeError("disk went away")

        monkeypatch.setattr(store_mod, "backfill_decided_by", failing)
        with pytest.raises(RuntimeError, match="disk went away"):
            Store(path)
        # The connection was closed ...
        with pytest.raises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
        # ... and the half-done backfill rolled back: every row is NULL.
        assert set(_deciders(path).values()) == {None}
        monkeypatch.setattr(store_mod, "backfill_decided_by", real)
        Store(path).close()
        assert _deciders(path) == _GOOD_EXPECTED
