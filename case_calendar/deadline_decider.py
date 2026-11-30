"""Who last decided a deadline's date and status, and how an entry ranks
against that decision.

Each deadline row records, in ``deadlines.decided_by``, what last set its
due date or status (its "decider"), as a short tagged string:

- ``entry:<id>`` — the docket entry with that CourtListener id;
- ``verify:<YYYY-MM-DD>`` — the verify pass, on that court-local day;
- ``unknown`` — no known decider (rows backfilled without one, or written
  with none).

``CaseSyncer._apply_deadline_action`` compares each entry's action with the
decider (:func:`order_against`): an entry the court filed before the decider
is held, so re-reading an older entry cannot undo a later decision. The
filing order is looked up live from the ``entries`` table rather than copied
into the column, because ``Store.mark_entry`` fills an entry's
``entry_number`` and ``date_filed`` in later (a webhook can deliver a stub
first), and a copy taken from the stub would stay unordered for good.

This module is pure apart from :func:`backfill_decided_by`, which the store
runs once per row when it opens a database from before the column existed.
It imports nothing from the store at run time, so the store can import it.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Optional, TypedDict

if TYPE_CHECKING:
    from .store import Store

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


# The largest id SQLite can store in an INTEGER column.
_MAX_ENTRY_ID = 2**63 - 1
_ENTRY_RE = re.compile(r"entry:([1-9][0-9]{0,18})")
_VERIFY_RE = re.compile(r"verify:([0-9]{4}-[0-9]{2}-[0-9]{2})")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

UNKNOWN = "unknown"

Order = Literal["earlier", "same", "later", "unordered"]


@dataclass(frozen=True)
class Decider:
    """A parsed ``decided_by`` value. Both fields None means unknown."""

    entry_id: Optional[int] = None
    verify_on: Optional[date] = None

    @property
    def unknown(self) -> bool:
        return self.entry_id is None and self.verify_on is None


def parse_decider(value: object) -> Decider:
    """Read a stored ``decided_by`` value.

    Anything that is not a string in one of the three shapes — a hand-edited
    number or BLOB, garbage text, an entry id outside 1..2**63-1, a verify
    day that is not a real date — reads as unknown.
    """
    if not isinstance(value, str):
        return Decider()
    m = _ENTRY_RE.fullmatch(value)
    if m:
        entry_id = int(m.group(1))
        return Decider(entry_id=entry_id) if entry_id <= _MAX_ENTRY_ID else Decider()
    m = _VERIFY_RE.fullmatch(value)
    if m:
        try:
            return Decider(verify_on=date.fromisoformat(m.group(1)))
        except ValueError:
            return Decider()
    return Decider()


def format_decider(
    *, entry_id: Optional[int] = None, verify_on: Optional[date] = None
) -> str:
    """The stored form of a decider: ``entry:<id>``, ``verify:<day>``, or
    ``unknown`` when neither is given."""
    if entry_id is not None:
        return f"entry:{entry_id}"
    if verify_on is not None:
        return f"verify:{verify_on.isoformat()}"
    return UNKNOWN


def normalize_decider(value: object) -> str:
    """Rewrite a ``decided_by`` value in its stored form; anything that does
    not parse becomes ``unknown``."""
    d = parse_decider(value)
    return format_decider(entry_id=d.entry_id, verify_on=d.verify_on)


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


FilingOrderLookup = Callable[[Iterable[int]], Mapping[int, EntryFilingOrder]]


def order_against(
    actor_id: int,
    actor: EntryFilingOrder,
    decider: Decider,
    lookup: FilingOrderLookup,
) -> Order:
    """How entry ``actor_id`` (filed at ``actor``) ranks against a row's
    decider.

    - ``"same"``: the actor is the decider entry, or a copy of it
      (:func:`same_logical_entry`).
    - ``"earlier"`` / ``"later"``: the actor was certainly filed before /
      after the decider entry (:func:`filed_later`), or before / after the
      day the verify pass ran.
    - ``"unordered"``: anything else — an unknown decider, a decider entry
      no longer in the store, a missing or malformed date, a same-day pair
      that :func:`filed_later` cannot order, or an entry filed on the day
      the verify pass ran.

    ``lookup`` is ``Store.get_entry_filing_order``.
    """
    if decider.entry_id is not None:
        if decider.entry_id == actor_id:
            return "same"
        found = lookup([decider.entry_id]).get(decider.entry_id)
        if found is None:
            return "unordered"
        if same_logical_entry(actor, found):
            return "same"
        if filed_later(actor, found):
            return "later"
        if filed_later(found, actor):
            return "earlier"
        return "unordered"
    if decider.verify_on is not None:
        day = _filing_day(actor["date_filed"])
        verify_day = decider.verify_on.isoformat()
        if day is None or day == verify_day:
            return "unordered"
        return "earlier" if day < verify_day else "later"
    return "unordered"


# --- one-time backfill for rows that predate the column --------------------

_VERIFY_AUDIT_LINE_RE = re.compile(r"^\s*\[verify-pass\]", re.MULTILINE)


def _positive_ids(raw: object) -> list[int]:
    """The distinct positive integer ids in a stored ``source_entry_ids``
    value, in order; anything that does not decode to a list gives none."""
    if not isinstance(raw, str):
        return []
    try:
        decoded = json.loads(raw)
    except ValueError:  # json.JSONDecodeError is a ValueError
        return []
    if not isinstance(decoded, list):
        return []
    ids = [
        v for v in decoded if isinstance(v, int) and not isinstance(v, bool) and v > 0
    ]
    return list(dict.fromkeys(ids))


def _utc_day(value: str) -> date:
    """The UTC calendar day of a stored ``last_updated`` timestamp; a value
    without an offset is read as UTC."""
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).date()


def _backfill_value(store: Store, row: Any) -> str:
    """The one-time ``decided_by`` value for an existing row.

    - A row the verify pass changed (an ``audit_notes`` line starting
      ``[verify-pass]``) gets ``verify:<UTC day of last_updated>``. The
      verify pass ran on or before that day, so the day is an upper bound.
    - Otherwise, the source entry filed after every other source entry
      (:func:`filed_later`); a row with a single source gets that source.
      When that latest filing is listed more than once (copies of one
      filing under several CourtListener docket ids, see
      :func:`same_logical_entry`), the copy with the lowest entry id.
    - Otherwise ``unknown``: no source is known to be the latest.
    """
    audit = row["audit_notes"]
    if isinstance(audit, str) and _VERIFY_AUDIT_LINE_RE.search(audit):
        return format_decider(verify_on=_utc_day(row["last_updated"]))
    ids = _positive_ids(row["source_entry_ids"])
    if len(ids) == 1:
        return format_decider(entry_id=ids[0])
    orders = store.get_entry_filing_order(ids)
    latest = [
        candidate
        for candidate in ids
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
            for other in ids
        )
    ]
    # Every member of ``latest`` is a copy of the others: two entries that
    # are each at least as late as the other cannot be different filings,
    # because filed_later never holds both ways.
    return format_decider(entry_id=min(latest)) if latest else UNKNOWN


def backfill_decided_by(store: Store) -> int:
    """Give every deadline row with a NULL ``decided_by`` its one-time value.

    Runs from ``Store._migrate`` whenever such a row exists: once for every
    row of a database from before the column, and again only for a NULL row
    written later by hand. The value is fixed once written; nothing here
    re-reads a row that already has one, even after its sources change.

    When reading a row raises (a value SQLite cannot decode, a malformed
    ``last_updated``, ...), the row gets ``unknown`` and a WARNING names it:
    the backfill runs every time a store with such a row opens, so one bad
    row must not stop every command. A failure outside the per-row read —
    the UPDATE, or the commit in ``Store._open`` — aborts the migration,
    which is rolled back and retried on the next open. The UPDATE re-checks
    for NULL, so a row another process filled in meanwhile is left alone.
    No summary is flagged stale: no date or status changes.

    Returns the number of rows given a decider other than ``unknown``.
    """
    # Read only the rowids up front (an integer SQLite can always return);
    # each row's other columns are read inside its own try.
    rowids = [
        r[0]
        for r in store.conn.execute(
            "SELECT rowid FROM deadlines WHERE decided_by IS NULL"
        ).fetchall()
    ]
    filled = unknown = gone = 0
    for rowid in rowids:
        label = f"rowid={rowid}"
        try:
            row = store.conn.execute(
                "SELECT case_id, deadline_key, audit_notes, last_updated, "
                "source_entry_ids FROM deadlines WHERE rowid=?",
                (rowid,),
            ).fetchone()
            if row is None:
                # Deleted by another process since the rowid read.
                gone += 1
                continue
            label = f"case={row['case_id']} key={row['deadline_key']!r}"
            value = _backfill_value(store, row)
        # Deliberately broad, as in the filing backfill of the same shape:
        # one row's bad data must never stop the store from opening, and
        # SQLite itself raises OperationalError for text it cannot decode,
        # so read failures cannot be told apart by class. The UPDATE below
        # sits outside this catch, so a real database failure still aborts.
        except Exception as exc:  # noqa: BLE001 — see the comment above
            log.warning(
                "decided_by backfill: can't read deadline %s (%s: %s); "
                "recording it as unknown",
                label,
                type(exc).__name__,
                str(exc)[:200],
            )
            value = UNKNOWN
        cur = store.conn.execute(
            "UPDATE deadlines SET decided_by=? WHERE rowid=? AND decided_by IS NULL",
            (value, rowid),
        )
        if cur.rowcount == 1:
            if value == UNKNOWN:
                unknown += 1
            else:
                filled += 1
    log.info(
        "decided_by backfill: %d deadline row(s) had no value; %d given a "
        "decider, %d set to unknown, %d already filled in by another "
        "process, %d deleted by another process",
        len(rowids),
        filled,
        unknown,
        len(rowids) - filled - unknown - gone,
        gone,
    )
    return filled
