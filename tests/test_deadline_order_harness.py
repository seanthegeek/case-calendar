"""The reviewers' brute-force harness, run through ``CaseSyncer.process_entry``.

Each case is a sequence of docket entries, all on one docket, filed on
consecutive days as consecutive entry numbers, each emitting deadline actions
for one key from the action palette (tests/filing_order_oracle.py). The
entries are processed in many arrival orders — and, separately, in filing
order followed by a re-read of an older entry — and every final deadline row
must equal what reading the entries in filing order gives (the oracle).
Entry ids are deliberately not in filing order.

The sets are the ones the reviewers ran against main (2,026 divergences on
the first set) and the decider build (426):

- four entries, the creating ADD first in filing order and first to arrive,
  in the other 5 orders (729 sequences, 3,645 runs);
- three entries, in all 6 arrival orders, so the creating entry is not
  always read first (81 sequences);
- three and four entries read in filing order, then one older entry re-read
  with changed text.
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from case_calendar import llm as llm_mod
from case_calendar.store import Store
from case_calendar.sync import CaseConfig, CaseSyncer

from .conftest import FakeCourtListener
from .filing_order_oracle import NAMES, oracle

_KEY = "reply"
_PALETTE: dict[str, dict[str, Any]] = {
    "ADD1": {"type": "ADD_DEADLINE", "title": "T", "local_date": "2027-05-31"},
    "ADD2": {"type": "ADD_DEADLINE", "title": "T", "local_date": "2027-06-14"},
    "RES2": {"type": "RESCHEDULE_DEADLINE", "local_date": "2027-06-14"},
    "RES3": {"type": "RESCHEDULE_DEADLINE", "local_date": "2027-06-21"},
    "RES-": {"type": "RESCHEDULE_DEADLINE"},
    "FILED": {"type": "MARK_FILED"},
    "CANCEL": {"type": "CANCEL_DEADLINE"},
}
_DOCKET = {
    "id": 100,
    "court_id": "mad",
    "docket_number": "1:25-cr-1",
    "case_name": "X",
    "absolute_url": "/d/",
    "date_modified": "2026-05-01T00:00:00-07:00",
    "date_last_filing": "2026-05-01",
}
_CASE = CaseConfig(case_id="c", name="X", dockets=[100], calendar="cyber")


@pytest.fixture
def run(monkeypatch):
    """Process the entries of ``seq`` (in filing order) in arrival
    ``order`` (an index may repeat: a re-read with changed text) on an
    emptied in-memory store; return the row's ``(due day, status)`` or None."""
    actions: dict[int, list[dict[str, Any]]] = {}

    def fake(*, entry, **_):
        return [dict(a) for a in actions.get(entry["id"], [{"type": "IGNORE"}])]

    monkeypatch.setattr(llm_mod, "extract_actions", fake)

    store = Store(":memory:")
    syncer = CaseSyncer(FakeCourtListener(dockets={100: dict(_DOCKET)}), store)

    def _run(seq: list[str], order: tuple[int, ...]) -> tuple[str, str] | None:
        # One store per test, emptied between runs (a fresh store per run
        # doubles the runtime).
        for table in ("entries", "deadlines", "deadline_actions"):
            store.conn.execute(f"DELETE FROM {table}")
        for read, i in enumerate(order, start=1):
            eid = 900 - i * 7  # ids not in filing order
            actions[eid] = [
                {**_PALETTE[name], "deadline_key": _KEY} for name in seq[i].split("+")
            ]
            syncer.process_entry(
                _CASE,
                100,
                {
                    "id": eid,
                    "docket": 100,
                    "entry_number": i + 1,
                    "date_filed": f"2026-01-{i + 1:02d}",
                    "date_modified": f"2026-02-{read:02d}T00:00:00-07:00",
                    # Changes every read, so a re-read is processed again.
                    "description": f"ORDER: reply due / filed, read {read}",
                    "short_description": "",
                    "recap_documents": [],
                },
            )
        rows = store.get_deadlines(_CASE.case_id)
        if not rows:
            return None
        return ((rows[0]["due_at_utc"] or "NONE")[:10], rows[0]["status"])

    yield _run
    store.close()


def _expected(seq: list[str]) -> tuple[str, str] | None:
    return oracle([(f"2026-01-{i + 1:02d}", i + 1, n) for i, n in enumerate(seq)])


def _divergences(run, n: int, orders_for) -> list[Any]:
    out = []
    for rest in itertools.product(NAMES, repeat=n - 1):
        seq = ["ADD1", *rest]
        expected = _expected(seq)
        for order in orders_for(n):
            got = run(seq, order)
            if got != expected:
                out.append((seq, order, expected, got))
    return out


def test_four_entries_creating_entry_read_first(run):
    # The in-order run plus the 5 other orders that read entry 0 first.
    def orders(n):
        return [(0, *p) for p in itertools.permutations(range(1, n))]

    assert _divergences(run, 4, orders) == []


def test_three_entries_in_every_arrival_order(run):
    def orders(n):
        return list(itertools.permutations(range(n)))

    assert _divergences(run, 3, orders) == []


@pytest.mark.parametrize("n", [3, 4])
def test_entries_in_filing_order_then_an_older_one_reread(run, n):
    def orders(n):
        return [(*range(n), i) for i in range(n - 1)]

    assert _divergences(run, n, orders) == []
