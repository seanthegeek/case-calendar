"""An independent model of reading a deadline's docket entries in filing order.

Used by tests/test_deadline_replay.py and tests/test_deadline_order_harness.py
to check ``case_calendar.deadline_replay`` (and sync's use of it) against the
documented rules. It deliberately imports nothing from the project: it sorts
the entries by (filing date, entry number) and applies each action in that
order, so a bug in the replay's ordering or fold cannot hide here too.

Entries are ``(date_filed, entry_number, actions)``; each action is one of
the palette names below. Every palette date is a whole day with the default
time, so "the same court-local day" is "the same date string" here.
"""

from __future__ import annotations

from typing import Optional

# name -> (kind, local_date): the action palette of the reviewers' harness.
PALETTE: dict[str, tuple[str, Optional[str]]] = {
    "ADD1": ("set", "2027-05-31"),  # ADD_DEADLINE 5/31
    "ADD2": ("set", "2027-06-14"),  # ADD_DEADLINE 6/14
    "RES2": ("set", "2027-06-14"),  # RESCHEDULE_DEADLINE 6/14
    "RES3": ("set", "2027-06-21"),  # RESCHEDULE_DEADLINE 6/21
    "RES-": ("text", None),  # RESCHEDULE_DEADLINE with no date
    "FILED": ("filed", None),  # MARK_FILED
    "CANCEL": ("cancel", None),  # CANCEL_DEADLINE with no date
}
# One entry's actions: a palette name, or several joined by "+" in the
# order the entry emits them ("CANCEL+ADD1": vacated and reset).
NAMES = [n for n in PALETTE if n != "ADD1"] + ["ADD1", "CANCEL+ADD1", "CANCEL+ADD2"]


def oracle(
    entries: list[tuple[str, int, str]],
) -> Optional[tuple[str, str]]:
    """``(due date, status)`` after reading ``entries`` in filing order, or
    None when no entry created the deadline."""
    row: Optional[list[str]] = None  # [due date, status]
    for _, _, names in sorted(entries, key=lambda e: (e[0], e[1])):
        for name in names.split("+"):
            kind, day = PALETTE[name]
            if kind == "set" and day is not None:
                if row is None:
                    row = [day, "pending"]
                else:
                    keep_met = row[1] == "met" and row[0] == day
                    row = [day, "met" if keep_met else "pending"]
            elif kind == "filed" and row is not None:
                row[1] = "met"
            elif kind == "cancel" and row is not None:
                row[1] = "cancelled"
            # "text" (a date-less reschedule) changes neither date nor
            # status; a filing or cancel with no row changes nothing.
    return (row[0], row[1]) if row is not None else None
