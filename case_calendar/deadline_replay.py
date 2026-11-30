"""Rebuild a deadline from its recorded actions, read in filing order.

Every deadline action that reaches the store is recorded in the
``deadline_actions`` table with the docket entry that produced it (or as a
verify-pass action, or as a baseline copied from a row that existed before
the table). Whenever an action arrives, the deadline's date, status and text
are rebuilt by replaying all of the key's recorded actions in the order the
court filed them, not the order sync happened to read them. Re-reading an
older entry therefore lands it back in its filing-order place, where a
later order or filing still overrides it.

Two steps, both pure:

- :func:`order_actions` puts the recorded actions in filing order. Each
  entry is placed before the first recorded entry the court filed after it
  (:func:`filed_later`), or before a baseline that covers it
  (:func:`baseline_covers`); otherwise after everything already recorded.
  Pairs that cannot be ordered — an entry with no entry number, two
  same-day entries on different PACER dockets, an entry with no filing date
  — keep the order they arrived in. Verify-pass actions and baselines
  always go after everything recorded before them.
- :func:`replay` folds the ordered actions into the deadline's fields.

The module imports nothing from the store or sync at run time, so both can
import it. Sync passes the date conversion in (``to_utc``).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, Optional, TypedDict
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)


class EntryFilingOrder(TypedDict):
    """Where one docket entry sits in the court's filing order.

    ``date_filed`` is the court's filing date (``YYYY-MM-DD``) and
    ``entry_number`` the PACER docket position ("[65]"), which is only
    comparable between entries of the same PACER docket — the same
    ``docket_id``, or the same ``docket_number`` and ``court_id`` when
    CourtListener split one PACER docket across several docket ids.
    """

    docket_id: int
    entry_number: Optional[int]
    date_filed: Optional[str]
    docket_number: Optional[str]
    court_id: Optional[str]


_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _filing_day(value: object) -> Optional[str]:
    """The ``YYYY-MM-DD`` day of a ``date_filed`` value, or None when it is
    missing or not shaped like a date. A value with a time after the day
    ("2026-01-01T23:00:00-05:00") counts as that day."""
    if not isinstance(value, str) or not _DAY_RE.match(value):
        return None
    return value[:10]


def _entry_number(value: object) -> Optional[int]:
    """An entry number, or None when it is missing or not an integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _same_pacer_docket(a: EntryFilingOrder, b: EntryFilingOrder) -> bool:
    """True when both entries are on one PACER docket: the same CourtListener
    docket id, or the same docket number in the same court (CourtListener
    can split one PACER docket across several docket ids, which share one
    entry numbering)."""
    return a["docket_id"] == b["docket_id"] or (
        bool(a["docket_number"] and a["court_id"])
        and (a["docket_number"], a["court_id"]) == (b["docket_number"], b["court_id"])
    )


def same_logical_entry(a: EntryFilingOrder, b: EntryFilingOrder) -> bool:
    """True when two entries are copies of one filing: the same PACER docket,
    the same filing day, and the same entry number (neither missing).

    This is the numbered case of ``summary._logical_entry_dedup_key`` (one
    PACER entry listed under two CourtListener docket ids), plus the filing
    day. The day is required because one CourtListener docket can reuse an
    entry number for a different filing: on gand 1:26-cr-00221 (docket id
    73384577) one entry #1 is the magistrate complaint filed 2026-03-20 and
    another #1 is the information filed 2026-05-21.
    """
    day_a, day_b = _filing_day(a["date_filed"]), _filing_day(b["date_filed"])
    num_a = _entry_number(a["entry_number"])
    return (
        day_a is not None
        and day_a == day_b
        and num_a is not None
        and num_a == _entry_number(b["entry_number"])
        and _same_pacer_docket(a, b)
    )


def filed_later(a: EntryFilingOrder, b: EntryFilingOrder) -> bool:
    """True when the court certainly filed entry ``a`` after entry ``b``.

    A later filing day decides. On the same day the PACER entry number
    decides, but only between entries of the same PACER docket (the same
    CourtListener docket id, or the same docket number in the same court
    when CourtListener split one PACER docket across several ids), because
    each PACER docket numbers its own entries. Anything else — a missing or
    malformed date, a same-day pair on different dockets, a missing entry
    number — is not known to be later. Two copies of one filing
    (:func:`same_logical_entry`) are not later than each other.
    """
    day_a, day_b = _filing_day(a["date_filed"]), _filing_day(b["date_filed"])
    if day_a is None or day_b is None:
        return False
    if day_a != day_b:
        return day_a > day_b
    num_a, num_b = _entry_number(a["entry_number"]), _entry_number(b["entry_number"])
    if num_a is None or num_b is None:
        return False
    return _same_pacer_docket(a, b) and num_a > num_b


def latest_source_ids(
    ids: Sequence[int], orders: Mapping[int, EntryFilingOrder]
) -> list[int]:
    """The ids in ``ids`` that the court filed after every other id.

    A single id is the latest on its own. Otherwise an id qualifies when it
    has a known filing position and, against every other id, it was either
    filed later (:func:`filed_later`) or is a copy of the same filing
    (:func:`same_logical_entry`); copies of the latest filing all qualify.
    An empty list means no id is known to be the latest (a tie that cannot
    be ordered, or an id with no known position).
    """
    unique = list(dict.fromkeys(ids))
    if len(unique) == 1:
        return unique
    return [
        candidate
        for candidate in unique
        if candidate in orders
        and all(
            other == candidate
            or (
                other in orders
                and (
                    filed_later(orders[candidate], orders[other])
                    or same_logical_entry(orders[candidate], orders[other])
                )
            )
            for other in unique
        )
    ]


# --- recorded actions ----------------------------------------------------

Source = Literal["entry", "verify", "baseline"]


class RecordedActions(TypedDict):
    """One ``deadline_actions`` row, as the store hands it to the replay.

    ``actions`` is the decoded ``actions_json``: for an ``entry`` or
    ``verify`` row the list of actions in the order they were emitted, for
    a ``baseline`` row one dict of row fields (see :class:`Baseline`).
    ``position`` is the entry's filing position (entry rows only): each
    field read live from ``entries`` / ``dockets`` when known there, else
    the value stored with the action when it was recorded.
    """

    action_id: int
    source: str
    entry_id: Optional[int]
    entry_docket_id: Optional[int]
    position: Optional[EntryFilingOrder]
    actions: Any
    court_tz: Optional[str]


class Baseline(TypedDict):
    """The row fields a baseline stores (its ``actions_json``).

    A baseline stands in for the history of a row that existed before
    actions were recorded (or that a maintenance script rewrote). Replaying
    it sets every field. ``source_entry_ids`` are the row's sources at the
    time; ``open_entry_ids`` are the ones whose re-read still applies after
    the baseline (the latest-filed source). ``frozen`` marks a row whose
    fields could not be read: replay leaves such a row alone.
    """

    title: Any
    due_at_utc: Any
    status: Any
    notes: Any
    significance: Any
    deadline_type: Any
    timezone: Any
    docket_id: Any
    source_entry_ids: list[int]
    open_entry_ids: list[int]
    frozen: bool


def _int_ids(value: object) -> list[int]:
    """The positive integer items of a list (anything else gives none)."""
    if not isinstance(value, list):
        return []
    return [
        v for v in value if isinstance(v, int) and not isinstance(v, bool) and v > 0
    ]


def is_frozen(item: RecordedActions) -> bool:
    """True for a baseline recorded for a row that could not be read."""
    return (
        item["source"] == "baseline"
        and isinstance(item["actions"], dict)
        and item["actions"].get("frozen") is True
    )


def baseline_source_ids(items: Iterable[RecordedActions]) -> list[int]:
    """The source ids of every baseline among ``items`` — the entries whose
    filing positions :func:`order_actions` needs."""
    return [
        sid
        for item in items
        if item["source"] == "baseline" and isinstance(item["actions"], dict)
        for sid in _int_ids(item["actions"].get("source_entry_ids"))
    ]


def baseline_covers(
    baseline: RecordedActions,
    item: RecordedActions,
    source_positions: Mapping[int, EntryFilingOrder],
) -> bool:
    """True when entry ``item`` sorts before ``baseline`` (so the baseline
    overrides it).

    That is the case for a source of the baseline row that is not one of
    its open entries, a copy of such a source (:func:`same_logical_entry`),
    and any entry filed before one of the row's sources. An open entry (the
    row's latest-filed source, or a copy of it) and an entry filed after
    every source sort after the baseline, so they still apply. So does an
    entry that cannot be ordered against any source.
    ``source_positions`` maps the baseline's source ids to their filing
    positions (unknown ids are left out).
    """
    fields = baseline["actions"]
    if not isinstance(fields, dict):
        return False
    sources = _int_ids(fields.get("source_entry_ids"))
    open_ids = set(_int_ids(fields.get("open_entry_ids")))
    eid = item["entry_id"]
    if eid in open_ids:
        return False
    if eid in sources:
        return True
    pos = item["position"]
    if pos is None:
        return False
    for sid in sources:
        spos = source_positions.get(sid)
        if spos is None:
            continue
        if filed_later(spos, pos):
            return True
        if sid not in open_ids and same_logical_entry(spos, pos):
            return True
    return False


def _goes_before(
    item: RecordedActions,
    other: RecordedActions,
    source_positions: Mapping[int, EntryFilingOrder],
) -> bool:
    if other["source"] == "baseline":
        return baseline_covers(other, item, source_positions)
    pos, other_pos = item["position"], other["position"]
    return (
        other["source"] == "entry"
        and pos is not None
        and other_pos is not None
        and filed_later(other_pos, pos)
    )


def order_actions(
    items: Iterable[RecordedActions],
    source_positions: Mapping[int, EntryFilingOrder],
) -> list[RecordedActions]:
    """Put recorded actions in filing order.

    Items are taken in arrival order (``action_id``; a re-read keeps its
    entry's first slot). An entry item is inserted before the first item
    already placed that is an entry the court filed after it, or a baseline
    that covers it (:func:`baseline_covers`); otherwise, and always for a
    verify-pass action or a baseline, it goes at the end. So a verify-pass
    action follows everything recorded before it — the evidence the pass
    could have seen — and an entry recorded after it follows it too unless
    it was filed before an entry the pass already knew.
    """
    ordered: list[RecordedActions] = []
    for item in sorted(items, key=lambda i: i["action_id"]):
        index = len(ordered)
        if item["source"] == "entry":
            for i, other in enumerate(ordered):
                if _goes_before(item, other, source_positions):
                    index = i
                    break
        ordered.insert(index, item)
    return ordered


# --- the fold --------------------------------------------------------------


class ReplayResult(TypedDict):
    """A deadline's fields after replaying its actions. ``timezone`` is the
    zone the dates were converted in; ``docket_id`` the docket of the entry
    that created the row in this replay (None when unknown)."""

    title: str
    due_at_utc: Optional[str]
    status: str
    notes: Optional[str]
    significance: Optional[str]
    deadline_type: Optional[str]
    timezone: str
    docket_id: Optional[int]


ToUtc = Callable[[Optional[str], Optional[str], str], Optional[str]]


def _local_day(due_at_utc: str, tz: str) -> str:
    """The court-local calendar day (``YYYY-MM-DD``) of a stored UTC due
    timestamp."""
    return (
        datetime.fromisoformat(due_at_utc).astimezone(ZoneInfo(tz)).date().isoformat()
    )


def same_due_day(old_due: Optional[str], new_due: Optional[str], tz: str) -> bool:
    """True when two stored due timestamps fall on the same court-local day
    in ``tz``, or are both absent (a conditional deadline with no date).

    Identical values are equal without a timezone lookup, so restating an
    unchanged date never parses the zone. A stored value that is not a
    timestamp is a different day.
    """
    if old_due == new_due:
        return True
    if not old_due or not new_due:
        return False
    try:
        return _local_day(old_due, tz) == _local_day(new_due, tz)
    except ValueError:
        return False


def _text(action: Mapping[str, Any], field: str) -> Optional[str]:
    """A non-empty string field of an action, else None."""
    value = action.get(field)
    return value if isinstance(value, str) and value else None


class _Skip(RuntimeError):
    """An action that cannot be applied (malformed); replay skips it."""


def _zone(tz: object) -> str:
    """``tz`` as a zone name; raises :class:`_Skip` when it is missing."""
    if not isinstance(tz, str) or not tz:
        raise _Skip("no timezone to read the date in")
    return tz


def _convert(action: Mapping[str, Any], tz: str, to_utc: ToUtc) -> Optional[str]:
    """The UTC due timestamp of a dated action, read in ``tz``.

    A malformed date gives None (stored date-less, as ``to_utc`` does); an
    unknown zone raises :class:`_Skip`.
    """
    local_time = action.get("local_time")
    if not isinstance(local_time, str):
        local_time = None
    try:
        return to_utc(action.get("local_date"), local_time, tz)
    except (ValueError, KeyError) as exc:
        # ZoneInfoNotFoundError is a KeyError; a malformed zone name is a
        # ValueError.
        raise _Skip(f"can't read the date in timezone {tz!r}: {exc}") from exc


def _set_text(state: dict[str, Any], action: Mapping[str, Any]) -> None:
    for field in ("title", "notes", "significance", "deadline_type"):
        value = _text(action, field)
        if value is not None:
            state[field] = value


def _apply(
    state: Optional[dict[str, Any]],
    action: Mapping[str, Any],
    item: RecordedActions,
    row_tz: Optional[str],
    fallback_title: str,
    to_utc: ToUtc,
) -> Optional[dict[str, Any]]:
    """One action folded into ``state`` (None: no row yet). Raises
    :class:`_Skip` for an action that cannot be applied."""
    atype = action["type"].upper()
    # The zone dates are read in: the existing row's (it stays the row's
    # zone), else the zone of the row this replay created, else the court
    # zone of the entry that is creating it.
    raw_tz = row_tz or (state["timezone"] if state else item["court_tz"])
    if atype == "MARK_FILED":
        if state is not None:
            state["status"] = "met"
        return state
    if atype == "CANCEL_DEADLINE":
        if state is not None:
            state["status"] = "cancelled"
            notes = _text(action, "notes")
            if notes is not None:
                state["notes"] = notes
            return state
        if not action.get("local_date"):
            return None
        tz = _zone(raw_tz)
        return {
            "title": _text(action, "title") or fallback_title,
            "due_at_utc": _convert(action, tz, to_utc),
            "status": "cancelled",
            "notes": _text(action, "notes"),
            "significance": _text(action, "significance") or "major",
            "deadline_type": _text(action, "deadline_type"),
            "timezone": tz,
            "docket_id": item["entry_docket_id"],
        }
    if not atype.endswith("_DEADLINE"):
        raise _Skip(f"unknown action type {atype!r}")
    # ADD_DEADLINE, RESCHEDULE_DEADLINE, and any other *_DEADLINE type (which
    # follows the RESCHEDULE rules).
    if action.get("local_date"):
        new_due = _convert(action, _zone(raw_tz), to_utc)
    elif atype == "ADD_DEADLINE":
        if not action.get("conditional"):
            raise _Skip("ADD_DEADLINE with no date that is not conditional")
        new_due = None
    else:
        # A date-less RESCHEDULE changes the text of an existing row only.
        if state is not None:
            _set_text(state, action)
        return state
    tz = _zone(raw_tz)
    if state is None:
        state = {
            "title": fallback_title,
            "due_at_utc": new_due,
            "status": "pending",
            "notes": None,
            "significance": None,
            "deadline_type": None,
            "timezone": tz,
            "docket_id": item["entry_docket_id"],
        }
    else:
        # Same-day rule: restating a met deadline's court-local day (a new
        # time on that day included) keeps it met. Anything else — a new
        # day, a met row made conditional, a cancelled or passed row —
        # becomes pending.
        keep_met = state["status"] == "met" and same_due_day(
            state["due_at_utc"], new_due, tz
        )
        state["status"] = "met" if keep_met else "pending"
        state["due_at_utc"] = new_due
    _set_text(state, action)
    return state


def _baseline_state(fields: object) -> Optional[dict[str, Any]]:
    """The row fields a baseline sets, or None when it is malformed (not a
    dict, or a required text field — title, status, timezone — that is not
    a non-empty string)."""
    if not isinstance(fields, dict) or not all(
        isinstance(fields.get(f), str) and fields.get(f)
        for f in ("title", "status", "timezone")
    ):
        return None
    return {
        "title": fields.get("title"),
        "due_at_utc": fields.get("due_at_utc"),
        "status": fields.get("status"),
        "notes": fields.get("notes"),
        "significance": fields.get("significance"),
        "deadline_type": fields.get("deadline_type"),
        "timezone": fields.get("timezone"),
        "docket_id": fields.get("docket_id"),
    }


def readable_baseline(fields: object) -> bool:
    """True when stored baseline fields can be replayed (see
    :func:`_baseline_state`)."""
    return _baseline_state(fields) is not None


def replay(
    ordered: Iterable[RecordedActions],
    *,
    row_tz: Optional[str],
    fallback_title: str,
    to_utc: ToUtc,
    label: str = "",
) -> Optional[ReplayResult]:
    """Fold actions (already in filing order) into a deadline's fields.

    ``row_tz`` is the existing row's timezone (None when the row does not
    exist yet); dates are converted in it, so a sibling docket in another
    zone cannot shift the wall-clock time. Returns None when no action
    created a row.

    Per action, in order:

    - ADD / RESCHEDULE with a date: sets the date. The status becomes
      ``met`` when the row was met and the new date is on the same
      court-local day, else ``pending`` (a cancelled row is revived).
      Creates the row when there is none.
    - Conditional ADD (no date): clears the date, same status rule.
    - RESCHEDULE without a date: text only, and only on an existing row.
    - MARK_FILED: ``met``, on an existing row only.
    - CANCEL: ``cancelled``; with a date and no row, creates a cancelled
      row.
    - Baseline: sets every field.

    Text fields (title, notes, significance, type) take the last non-empty
    value in filing order; MARK_FILED writes no text and CANCEL writes only
    notes. Replay never produces ``passed`` (the clock sets that). A
    malformed action is skipped with a WARNING (``label`` names the
    deadline in it); replay never raises for stored data.
    """
    state: Optional[dict[str, Any]] = None
    for item in ordered:
        if item["source"] == "baseline":
            baseline_state = _baseline_state(item["actions"])
            if baseline_state is not None:
                state = baseline_state
            else:
                log.warning(
                    "deadline replay %s: skipping malformed baseline (action %s)",
                    label,
                    item["action_id"],
                )
            continue
        actions = item["actions"]
        if not isinstance(actions, list):
            actions = [actions]
        for action in actions:
            try:
                if not isinstance(action, dict) or not isinstance(
                    action.get("type"), str
                ):
                    raise _Skip("not an action with a type")
                state = _apply(
                    state,
                    action,
                    item,
                    row_tz,
                    fallback_title,
                    to_utc,
                )
            except _Skip as exc:
                log.warning(
                    "deadline replay %s: skipping a stored action of %s %s "
                    "(action %s): %s",
                    label,
                    item["source"],
                    item["entry_id"] if item["entry_id"] is not None else "",
                    item["action_id"],
                    exc,
                )
    if state is None:
        return None
    return ReplayResult(
        title=state["title"],
        due_at_utc=state["due_at_utc"],
        status=state["status"],
        notes=state["notes"],
        significance=state["significance"],
        deadline_type=state["deadline_type"],
        timezone=state["timezone"],
        docket_id=state["docket_id"],
    )


# --- baselines for rows that predate recorded actions ---------------------

_VERIFY_AUDIT_LINE_RE = re.compile(r"^\s*\[verify-pass\]", re.MULTILINE)


def decode_entry_ids(raw: object) -> list[int]:
    """The distinct positive integer ids in a stored ``source_entry_ids``
    value, in order; anything that does not decode to a list gives none."""
    if not isinstance(raw, str):
        return []
    try:
        decoded = json.loads(raw)
    except (ValueError, RecursionError):  # JSONDecodeError is a ValueError
        return []
    return list(dict.fromkeys(_int_ids(decoded)))


def open_entry_ids(
    audit_notes: object,
    source_ids: Sequence[int],
    orders: Mapping[int, EntryFilingOrder],
) -> list[int]:
    """The sources whose re-read still applies after a baseline.

    The latest-filed source (:func:`latest_source_ids`; every copy of it
    when CourtListener lists that filing under two docket ids). Empty when
    the row's audit notes have a ``[verify-pass]`` line — the verify pass
    changed the row on evidence no source shows, so no source re-read may
    undo it — or when no source is known to be the latest.
    """
    if isinstance(audit_notes, str) and _VERIFY_AUDIT_LINE_RE.search(audit_notes):
        return []
    return latest_source_ids(source_ids, orders)
