"""Tests for case_calendar.deadline_replay: the filing-order rule, the
ordering of recorded actions, the fold, and the baseline helpers. The
replay is checked against an independent model of reading entries in
filing order (tests/filing_order_oracle.py), on every arrival order of the
reviewers' action palette."""

from __future__ import annotations

import itertools
import logging
from typing import Any

import pytest

from case_calendar.deadline_replay import (
    EntryFilingOrder,
    RecordedActions,
    ReplayResult,
    baseline_covers,
    baseline_source_ids,
    decode_entry_ids,
    filed_later,
    is_frozen,
    latest_source_ids,
    open_entry_ids,
    order_actions,
    readable_baseline,
    replay,
    same_due_day,
    same_logical_entry,
)
from case_calendar.sync import _deadline_local_to_utc

from .filing_order_oracle import NAMES, oracle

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

    def test_r5_a_filing_time_after_the_day_is_ignored(self):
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


# --- recorded actions, ordering and the fold ---

NY = "America/New_York"
DOCKET_NUMBER = "1:25-cr-00001"  # the same PACER docket _order uses


def _entry(
    action_id: int,
    entry_id: int,
    actions: Any,
    *,
    day: Any = "2026-01-01",
    number: Any = None,
    docket_id: int = 1,
    docket_number: str | None = DOCKET_NUMBER,
    court_id: str | None = "mad",
    court_tz: str | None = NY,
) -> RecordedActions:
    return RecordedActions(
        action_id=action_id,
        source="entry",
        entry_id=entry_id,
        entry_docket_id=docket_id,
        position=EntryFilingOrder(
            docket_id=docket_id,
            entry_number=number,
            date_filed=day,
            docket_number=docket_number,
            court_id=court_id,
        ),
        actions=actions,
        court_tz=court_tz,
    )


def _verify(action_id: int, actions: Any) -> RecordedActions:
    return RecordedActions(
        action_id=action_id,
        source="verify",
        entry_id=None,
        entry_docket_id=None,
        position=None,
        actions=actions,
        court_tz=NY,
    )


def _baseline(action_id: int, fields: Any = None, **overrides: Any) -> RecordedActions:
    if fields is None:
        fields = {
            "title": "Reply",
            "due_at_utc": "2026-05-31T20:00:00+00:00",
            "status": "met",
            "notes": "baseline notes",
            "significance": "major",
            "deadline_type": "reply",
            "timezone": NY,
            "docket_id": 1,
            "source_entry_ids": [],
            "open_entry_ids": [],
            "frozen": False,
            **overrides,
        }
    return RecordedActions(
        action_id=action_id,
        source="baseline",
        entry_id=None,
        entry_docket_id=None,
        position=None,
        actions=fields,
        court_tz=NY,
    )


def _add(day: str = "2026-05-31", **extra: Any) -> dict[str, Any]:
    return {"type": "ADD_DEADLINE", "local_date": day, **extra}


def _res(day: str | None = None, **extra: Any) -> dict[str, Any]:
    action: dict[str, Any] = {"type": "RESCHEDULE_DEADLINE", **extra}
    if day is not None:
        action["local_date"] = day
    return action


FILED = {"type": "MARK_FILED"}
CANCEL = {"type": "CANCEL_DEADLINE"}


def _replay(
    items: list[RecordedActions],
    positions: dict[int, EntryFilingOrder] | None = None,
    row_tz: str | None = None,
) -> ReplayResult | None:
    return replay(
        order_actions(items, positions or {}),
        row_tz=row_tz,
        fallback_title="Fallback Title",
        to_utc=_deadline_local_to_utc,
        label="test",
    )


def _day_status(result: ReplayResult | None) -> tuple[str, str] | None:
    if result is None:
        return None
    return ((result["due_at_utc"] or "NONE")[:10], result["status"])


# The reviewers' palette as recorded actions.
_PALETTE_ACTIONS: dict[str, dict[str, Any]] = {
    "ADD1": _add("2027-05-31", title="T"),
    "ADD2": _add("2027-06-14", title="T"),
    "RES2": _res("2027-06-14"),
    "RES3": _res("2027-06-21"),
    "RES-": _res(),
    "FILED": FILED,
    "CANCEL": CANCEL,
}


def _palette_actions(name: str) -> list[dict[str, Any]]:
    return [dict(_PALETTE_ACTIONS[n]) for n in name.split("+")]


def _palette_run(seq: list[str], order: tuple[int, ...]) -> tuple[str, str] | None:
    """Replay entries ``seq`` (in filing order: entry i is filed on day i+1
    as #i+1) recorded in arrival ``order``."""
    items = [
        _entry(
            slot,
            900 - i * 7,
            _palette_actions(seq[i]),
            day=f"2026-01-{i + 1:02d}",
            number=i + 1,
        )
        for slot, i in enumerate(order)
    ]
    return _day_status(_replay(items))


class TestReplayMatchesTheOracle:
    """Every arrival order of every four-entry sequence from the palette
    replays to what reading the entries in filing order gives."""

    @pytest.mark.parametrize("first", NAMES)
    def test_every_arrival_order_of_four_entries(self, first):
        divergences = []
        for rest in itertools.product(NAMES, repeat=3):
            seq = [first, *rest]
            expected = oracle(
                [(f"2026-01-{i + 1:02d}", i + 1, name) for i, name in enumerate(seq)]
            )
            for order in itertools.permutations(range(4)):
                got = _palette_run(seq, order)
                if got != expected:
                    divergences.append((seq, order, expected, got))
        assert divergences == []

    def test_f1_filing_arriving_last_keeps_the_restated_deadline_met(self):
        # An order sets 5/31 (#1), the reply is filed (#2), a later order
        # restates 5/31 (#3); the filing is read last.
        seq = ["ADD1", "FILED", "ADD1"]
        assert _palette_run(seq, (0, 2, 1)) == ("2027-05-31", "met")
        assert oracle([("2026-01-01", 1, "ADD1"), ("2026-01-02", 2, "FILED")]) == (
            "2027-05-31",
            "met",
        )

    def test_f2_extension_arriving_last_is_the_date_the_filing_met(self):
        # Order 5/31 (#1), extension to 6/14 (#2), reply filed (#3); the
        # extension is read last.
        seq = ["ADD1", "RES2", "FILED"]
        assert _palette_run(seq, (0, 2, 1)) == ("2027-06-14", "met")
        assert oracle([(f"2026-01-0{i + 1}", i + 1, n) for i, n in enumerate(seq)]) == (
            "2027-06-14",
            "met",
        )


class TestOrderActions:
    def test_an_entry_goes_before_the_first_entry_filed_after_it(self):
        e3 = _entry(1, 30, [], day="2026-01-03")
        e1 = _entry(2, 10, [], day="2026-01-01")
        e2 = _entry(3, 20, [], day="2026-01-02")
        assert [i["entry_id"] for i in order_actions([e3, e1, e2], {})] == [10, 20, 30]

    def test_items_are_taken_in_arrival_order_not_list_order(self):
        # Two same-day unnumbered entries: arrival (action_id) decides.
        a = _entry(2, 10, [])
        b = _entry(1, 20, [])
        assert [i["entry_id"] for i in order_actions([a, b], {})] == [20, 10]

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            # Same day, one numbered and one unnumbered.
            ({"number": 5}, {"number": None}),
            # Same day, numbered, on two different PACER dockets.
            (
                {"number": 9},
                {"number": 2, "docket_id": 2, "docket_number": "1:25-cr-00002"},
            ),
            # No filing date.
            ({"day": None, "number": 9}, {"day": "2026-01-01", "number": 1}),
        ],
    )
    def test_pairs_that_cannot_be_ordered_keep_arrival_order(self, first, second):
        a = _entry(1, 10, [_add("2026-05-31")], **first)
        b = _entry(2, 20, [_add("2026-06-14")], **second)
        assert [i["entry_id"] for i in order_actions([a, b], {})] == [10, 20]
        assert [i["entry_id"] for i in order_actions([b, a], {})] == [10, 20]
        assert _day_status(_replay([a, b])) == ("2026-06-14", "pending")

    def test_a_verify_action_goes_after_everything_recorded_before_it(self):
        e1 = _entry(1, 10, [_add("2026-05-31")], day="2026-05-01")
        v = _verify(2, [_res("2026-06-14")])
        # Filed before the verify run but recorded after it, and after
        # every entry the pass knew: it follows the verify action (F3).
        e5 = _entry(3, 50, [_res("2026-06-21")], day="2026-05-19")
        assert [i["action_id"] for i in order_actions([e1, v, e5], {})] == [1, 2, 3]
        assert _day_status(_replay([e1, v, e5])) == ("2026-06-21", "pending")
        # An entry filed before one the pass knew goes before both.
        e0 = _entry(4, 5, [_add("2026-04-30")], day="2026-04-01")
        assert [i["action_id"] for i in order_actions([e1, v, e5, e0], {})] == [
            4,
            1,
            2,
            3,
        ]

    def test_a_reread_of_the_entry_the_verify_pass_knew_keeps_its_slot(self):
        # R2: the creating entry is re-read after the verify pass extended
        # the deadline; its slot is still before the verify action.
        e1 = _entry(1, 10, [_add("2026-05-31")])
        v = _verify(2, [_res("2026-06-14")])
        assert _day_status(_replay([v, e1])) == ("2026-06-14", "pending")

    def test_baselines_go_at_the_end_of_what_was_recorded_before_them(self):
        e = _entry(1, 10, [], day="2026-01-01")
        b = _baseline(2)
        assert [i["action_id"] for i in order_actions([b, e], {})] == [1, 2]


class TestBaselineCovers:
    def _positions(self) -> dict[int, EntryFilingOrder]:
        # Sources: 11 (1/1 #11), 12 (1/3 #12, the latest), 13 (1/2 #13);
        # 42 is a copy of 11 under docket id 2 (same PACER docket).
        return {
            11: _order("2026-01-01", 11),
            12: _order("2026-01-03", 12),
            13: _order("2026-01-02", 13),
        }

    def _base(self) -> RecordedActions:
        return _baseline(1, source_entry_ids=[11, 12, 13, 999], open_entry_ids=[12])

    @pytest.mark.parametrize(
        ("item", "covered"),
        [
            # A source that is not open: covered.
            (_entry(2, 13, [], day="2026-01-02", number=13), True),
            # The open source: not covered.
            (_entry(2, 12, [], day="2026-01-03", number=12), False),
            # A source with no known position is covered by its id.
            (_entry(2, 999, [], day="2027-01-01", number=1), True),
            # A copy of a non-open source (another docket id, same PACER
            # docket, day and number).
            (_entry(2, 42, [], day="2026-01-01", number=11, docket_id=2), True),
            # A copy of the open source.
            (_entry(2, 43, [], day="2026-01-03", number=12, docket_id=2), False),
            # Never seen, filed before a source (between 11 and 12).
            (_entry(2, 50, [], day="2026-01-02", number=14), True),
            # Never seen, filed after every source.
            (_entry(2, 60, [], day="2026-01-04", number=1), False),
            # Same day as the latest source but unnumbered: cannot be
            # ordered against it, and not before any source.
            (_entry(2, 70, [], day="2026-01-03"), False),
        ],
    )
    def test_covers(self, item, covered):
        assert baseline_covers(self._base(), item, self._positions()) is covered

    def test_a_copy_of_a_source_is_covered_when_no_source_is_open(self):
        # A verify-pass row: every source is closed, including the latest
        # (12). A copy of 12 under another docket id is filed before no
        # source, so only the copy rule covers it.
        base = _baseline(1, source_entry_ids=[11, 12], open_entry_ids=[])
        copy = _entry(2, 43, [], day="2026-01-03", number=12, docket_id=2)
        assert baseline_covers(base, copy, self._positions()) is True
        other_court = _entry(
            2, 44, [], day="2026-01-03", number=12, docket_id=3, court_id="nysd"
        )
        assert baseline_covers(base, other_court, self._positions()) is False

    def test_an_entry_with_no_position_is_not_covered(self):
        item = _entry(2, 80, [])
        item["position"] = None
        assert baseline_covers(self._base(), item, self._positions()) is False

    def test_a_malformed_baseline_covers_nothing(self):
        assert (
            baseline_covers(
                _baseline(1, fields=["not", "a", "dict"]),
                _entry(2, 11, []),
                {},
            )
            is False
        )

    def test_covered_entries_go_before_the_baseline_and_change_nothing(self):
        base = self._base()
        older = _entry(2, 13, [CANCEL], day="2026-01-02", number=13)
        assert [
            i["action_id"] for i in order_actions([base, older], self._positions())
        ] == [2, 1]
        assert _day_status(_replay([base, older], self._positions())) == (
            "2026-05-31",
            "met",
        )

    def test_the_open_source_reread_applies_after_the_baseline(self):
        base = self._base()
        latest = _entry(2, 12, [_add("2026-06-14")], day="2026-01-03", number=12)
        assert _day_status(_replay([base, latest], self._positions())) == (
            "2026-06-14",
            "pending",
        )

    def test_baseline_source_ids(self):
        items = [
            self._base(),
            _baseline(2, fields="garbage"),
            _entry(3, 50, []),
        ]
        assert baseline_source_ids(items) == [11, 12, 13, 999]


class TestFold:
    def test_same_day_is_compared_in_the_rows_timezone_not_utc(self):
        # 11:59 PM in New York on 5/31 is 03:59 UTC on 6/1; restating 5/31
        # (default 4 PM, 20:00 UTC on 5/31) is the same court-local day.
        items = [
            _entry(1, 10, [_add(local_time="23:59")], day="2026-05-01"),
            _entry(2, 20, [FILED], day="2026-05-02"),
            _entry(3, 30, [_add()], day="2026-05-03"),
        ]
        result = _replay(items)
        assert result is not None
        assert (result["due_at_utc"], result["status"]) == (
            "2026-05-31T20:00:00+00:00",
            "met",
        )

    def test_a_new_day_on_a_met_row_is_pending(self):
        items = [
            _entry(1, 10, [_add()], day="2026-05-01"),
            _entry(2, 20, [FILED], day="2026-05-02"),
            _entry(3, 30, [_res("2026-06-01")], day="2026-05-03"),
        ]
        assert _day_status(_replay(items)) == ("2026-06-01", "pending")

    def test_the_row_timezone_is_used_over_the_entrys_court(self):
        # A sibling docket in Los Angeles extends a New York deadline: the
        # date is read in New York (row_tz).
        items = [
            _entry(1, 10, [_add(local_time="09:00")], court_tz="America/Los_Angeles")
        ]
        result = _replay(items, row_tz=NY)
        assert result is not None
        assert (result["due_at_utc"], result["timezone"]) == (
            "2026-05-31T13:00:00+00:00",
            NY,
        )
        # Without an existing row, the creating entry's court zone.
        result = _replay(items)
        assert result is not None
        assert (result["due_at_utc"], result["timezone"]) == (
            "2026-05-31T16:00:00+00:00",
            "America/Los_Angeles",
        )

    def test_cancel_then_add_in_one_entry_revives_and_add_then_cancel_cancels(self):
        base = _entry(1, 10, [_add()], day="2026-05-01")
        reset = _entry(2, 20, [CANCEL, _add()], day="2026-05-02")
        assert _day_status(_replay([base, reset])) == ("2026-05-31", "pending")
        vacate = _entry(2, 20, [_add(), CANCEL], day="2026-05-02")
        assert _day_status(_replay([base, vacate])) == ("2026-05-31", "cancelled")

    def test_dateless_reschedule_changes_text_only(self):
        # S1: it does not revive a cancelled row ...
        items = [
            _entry(1, 10, [_add()], day="2026-05-01"),
            _entry(2, 20, [CANCEL], day="2026-05-02"),
            _entry(3, 30, [_res(notes="to be reset")], day="2026-05-03"),
        ]
        result = _replay(items)
        assert result is not None
        assert (result["status"], result["notes"]) == ("cancelled", "to be reset")
        # ... and creates no row.
        assert _replay([_entry(1, 30, [_res(notes="x")])]) is None

    def test_mark_filed_or_dateless_cancel_before_the_row_is_kept_for_later(self):
        filed = _entry(1, 20, [FILED], day="2026-05-10")
        assert _replay([filed]) is None
        order = _entry(2, 10, [_add()], day="2026-05-01")
        assert _day_status(_replay([filed, order])) == ("2026-05-31", "met")
        cancel = _entry(1, 20, [CANCEL], day="2026-05-10")
        assert _day_status(_replay([cancel, order])) == ("2026-05-31", "cancelled")

    def test_conditional_add_clears_the_date(self):
        cond = {"type": "ADD_DEADLINE", "conditional": True, "notes": "21 days after X"}
        items = [
            _entry(1, 10, [_add()], day="2026-05-01"),
            _entry(2, 20, [FILED], day="2026-05-02"),
            _entry(3, 30, [cond], day="2026-05-03"),
        ]
        result = _replay(items)
        assert result is not None
        assert (result["due_at_utc"], result["status"]) == (None, "pending")
        # Met and date-less, restated date-less: the same "day".
        items = [
            _entry(1, 10, [cond], day="2026-05-01"),
            _entry(2, 20, [FILED], day="2026-05-02"),
            _entry(3, 30, [cond], day="2026-05-03"),
        ]
        assert _day_status(_replay(items)) == ("NONE", "met")

    def test_a_dated_cancel_with_no_row_creates_a_cancelled_row(self):
        items = [
            _entry(1, 10, [{"type": "CANCEL_DEADLINE", "local_date": "2026-05-31"}])
        ]
        assert _replay(items) == {
            "title": "Fallback Title",
            "due_at_utc": "2026-05-31T20:00:00+00:00",
            "status": "cancelled",
            "notes": None,
            "significance": "major",
            "deadline_type": None,
            "timezone": NY,
            "docket_id": 1,
        }

    def test_text_takes_the_last_non_empty_value_in_filing_order(self):
        items = [
            # Read last, filed second: its text wins over entry 10's.
            _entry(
                3,
                20,
                [_res(title="Reply (9 AM)", notes="second", significance="minor")],
                day="2026-05-02",
            ),
            _entry(
                1,
                10,
                [_add(title="Reply", notes="first", deadline_type="reply")],
                day="2026-05-01",
            ),
            # Filed third: empty text and a filing (even one carrying text)
            # leave the text alone.
            _entry(
                2,
                30,
                [_res(title="", notes=None), {**FILED, "title": "x", "notes": "x"}],
                day="2026-05-03",
            ),
            # A cancel writes notes only.
            _entry(
                4,
                40,
                [{**CANCEL, "title": "ignored", "notes": "vacated"}],
                day="2026-05-04",
            ),
        ]
        result = _replay(items)
        assert result is not None
        assert (
            result["title"],
            result["notes"],
            result["significance"],
            result["deadline_type"],
            result["status"],
        ) == ("Reply (9 AM)", "vacated", "minor", "reply", "cancelled")

    def test_an_unknown_deadline_type_follows_the_reschedule_rules(self):
        items = [
            _entry(1, 10, [{"type": "EXTEND_DEADLINE", "local_date": "2026-05-31"}]),
            _entry(
                2, 20, [{"type": "EXTEND_DEADLINE", "notes": "n"}], day="2026-01-02"
            ),
        ]
        result = _replay(items)
        assert result is not None
        assert (result["due_at_utc"], result["notes"]) == (
            "2026-05-31T20:00:00+00:00",
            "n",
        )
        assert _replay([_entry(1, 10, [{"type": "EXTEND_DEADLINE"}])]) is None

    def test_a_baseline_sets_every_field_and_replay_never_produces_passed(self):
        base = _baseline(1, status="passed", title="Old", notes="old")
        assert _replay([base]) == {
            "title": "Old",
            "due_at_utc": "2026-05-31T20:00:00+00:00",
            "status": "passed",
            "notes": "old",
            "significance": "major",
            "deadline_type": "reply",
            "timezone": NY,
            "docket_id": 1,
        }
        # A restatement after it is pending (sync keeps a passed row at the
        # identical time passed).
        later = _entry(2, 10, [_add()], day="2026-01-01")
        assert _day_status(_replay([base, later])) == ("2026-05-31", "pending")

    def test_a_malformed_date_stores_the_row_date_less(self):
        assert _day_status(_replay([_entry(1, 10, [_add("2026-02-30")])])) == (
            "NONE",
            "pending",
        )

    def test_a_non_text_time_is_read_as_no_time(self):
        result = _replay([_entry(1, 10, [_add(local_time=900)])])
        assert result is not None
        assert result["due_at_utc"] == "2026-05-31T20:00:00+00:00"

    @pytest.mark.parametrize(
        ("item", "message"),
        [
            (_entry(2, 20, "not a list of actions"), "not an action with a type"),
            (_entry(2, 20, [["nested"]]), "not an action with a type"),
            (
                _entry(2, 20, [{"local_date": "2026-06-01"}]),
                "not an action with a type",
            ),
            (_entry(2, 20, [{"type": 5}]), "not an action with a type"),
            (
                _entry(2, 20, [{"type": "ADD_HEARING"}]),
                "unknown action type 'ADD_HEARING'",
            ),
            (_entry(2, 20, [{"type": "ADD_DEADLINE"}]), "not conditional"),
            (_entry(2, 20, None), "not an action with a type"),
        ],
    )
    def test_a_malformed_action_is_skipped_with_a_warning(self, caplog, item, message):
        first = _entry(1, 10, [_add()], day="2025-12-01")
        with caplog.at_level(logging.WARNING, logger="case_calendar.deadline_replay"):
            assert _day_status(_replay([first, item])) == ("2026-05-31", "pending")
        (record,) = caplog.records
        assert record.getMessage().startswith(
            "deadline replay test: skipping a stored action of entry 20 (action 2): "
        )
        assert message in record.getMessage()

    @pytest.mark.parametrize("zone", ["Not/AZone", "../etc", None, ""])
    def test_an_action_whose_date_cannot_be_read_in_the_zone_is_skipped(
        self, caplog, zone
    ):
        with caplog.at_level(logging.WARNING, logger="case_calendar.deadline_replay"):
            assert _replay([_entry(1, 10, [_add()], court_tz=zone)]) is None
            assert (
                _replay(
                    [
                        _entry(
                            1,
                            10,
                            [{**CANCEL, "local_date": "2026-05-31"}],
                            court_tz=zone,
                        )
                    ]
                )
                is None
            )
        assert len(caplog.records) == 2
        # A date-less change to an existing row never reads the zone.
        base = _baseline(1, timezone="Not/AZone")
        assert _day_status(
            _replay([base, _entry(2, 10, [_res(notes="n"), FILED])])
        ) == (
            "2026-05-31",
            "met",
        )

    @pytest.mark.parametrize(
        "fields",
        [
            "not a dict",
            {"title": "", "status": "met", "timezone": NY},
            {"title": "T", "status": None, "timezone": NY},
            {"title": "T", "status": "met", "timezone": 5},
        ],
    )
    def test_a_malformed_baseline_is_skipped_with_a_warning(self, caplog, fields):
        assert readable_baseline(fields) is False
        with caplog.at_level(logging.WARNING, logger="case_calendar.deadline_replay"):
            assert _replay([_baseline(1, fields=fields)]) is None
        assert [r.getMessage() for r in caplog.records] == [
            "deadline replay test: skipping malformed baseline (action 1)"
        ]

    def test_a_met_baseline_with_an_unreadable_due_is_not_the_same_day(self):
        base = _baseline(1, due_at_utc="not a time")
        later = _entry(2, 10, [_add()])
        assert _day_status(_replay([base, later])) == ("2026-05-31", "pending")

    def test_is_frozen(self):
        assert is_frozen(_baseline(1, fields={"frozen": True})) is True
        assert is_frozen(_baseline(1)) is False
        assert is_frozen(_baseline(1, fields="x")) is False
        assert is_frozen(_entry(1, 10, {"frozen": True})) is False


class TestSameDueDay:
    @pytest.mark.parametrize(
        ("old", "new", "expected"),
        [
            (None, None, True),
            ("x", "x", True),  # identical: no parsing, no zone
            ("2026-05-31T20:00:00+00:00", None, False),
            (None, "2026-05-31T20:00:00+00:00", False),
            ("2026-06-01T03:59:00+00:00", "2026-05-31T20:00:00+00:00", True),
            ("2026-06-01T20:00:00+00:00", "2026-05-31T20:00:00+00:00", False),
            ("garbage", "2026-05-31T20:00:00+00:00", False),
        ],
    )
    def test_same_due_day(self, old, new, expected):
        assert same_due_day(old, new, NY) is expected


class TestBaselineHelpers:
    def test_latest_source_ids(self):
        orders = {
            11: _order("2026-01-01", 11),
            12: _order("2026-01-03", 12),
            # 41 and 42: one filing under two docket ids.
            41: _order("2026-01-05", 40, docket_id=2),
            42: _order("2026-01-05", 40),
            # 22: no number on 12's day.
            22: _order("2026-01-03", None),
        }
        assert latest_source_ids([11, 12], orders) == [12]
        assert latest_source_ids([11, 42, 41], orders) == [42, 41]
        assert latest_source_ids([12, 22], orders) == []
        # A single source wins without a known position; a missing one
        # among several leaves none known to be the latest.
        assert latest_source_ids([999, 999], {}) == [999]
        assert latest_source_ids([11, 999], orders) == []
        assert latest_source_ids([], {}) == []

    def test_open_entry_ids(self):
        orders = {12: _order("2026-01-03", None)}
        assert open_entry_ids(None, [12], orders) == [12]
        assert open_entry_ids("[dedupe] merged", [12], orders) == [12]
        assert (
            open_entry_ids("[dedupe] x\n\n  [verify-pass] Extended", [12], orders) == []
        )

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('[3, 1, 3, true, -1, 0, 2.5, "4"]', [3, 1]),
            ("{}", []),
            ("x", []),
            ("[" * 100_000 + "]" * 100_000, []),
            (b"[1]", []),
            (None, []),
        ],
    )
    def test_decode_entry_ids(self, raw, expected):
        assert decode_entry_ids(raw) == expected
