"""Date rules for the filings that met a deadline.

Shared by the summary pipeline (which filings the model gets), the store
(``Store.is_deadline_filing_entry``), and the one-time backfill
(``filing_backfill``), so all three read a deadline's due date and a
filing's date the same way. No imports from the rest of the package, so any
module can use it without an import cycle.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

# A filing docketed up to this many days after the due date still reaches
# the model as a document and link target, but WITHOUT a date: its docketing
# date can trail the date it was actually served. anthropic-v-dow entry
# 472206093 ("RESPONDENT SUPPLEMENTAL BRIEF ... [Service Date: 07/24/2026]")
# was docketed 07/27 against a 07/24 deadline. Later than this, the entry is
# more likely something else than a late filing, so it is ignored.
FILING_LATE_GRACE_DAYS = 7


_UTC = ZoneInfo("UTC")


def stored_timezone(value: Any) -> ZoneInfo:
    """The timezone a stored row's ``timezone`` value names, or UTC.

    Only a non-empty ``str`` that ``ZoneInfo`` can load names a timezone.
    Anything else — NULL or empty, a BLOB or a number from a hand-edited
    row, an unknown name (ZoneInfoNotFoundError, a KeyError), a malformed
    one (ValueError), or one too long to use as a file name (OSError: the
    zone database is looked up by path) — resolves to UTC, one rule for
    every unreadable value. UTC rather than "no date": the row's due date
    is stored in UTC, so reading it in UTC is off by at most a day near
    midnight, while "no date" would silently drop a valid filing; it is
    also what an unknown name already did before this helper existed.
    """
    if not isinstance(value, str) or not value:
        return _UTC
    try:
        return ZoneInfo(value)
    except (KeyError, ValueError, OSError):
        return _UTC


def due_local_date(deadline: dict[str, Any]) -> Optional[str]:
    """The deadline's due date in the court's local time (``YYYY-MM-DD``),
    read with the row's own ``timezone`` (:func:`stored_timezone`: an
    unreadable timezone reads as UTC); None when the row has no due date or
    one that can't be read (not ISO, or outside the dates Python can
    represent once shifted)."""
    due = deadline.get("due_at_utc")
    if not due:
        return None
    try:
        dt = datetime.fromisoformat(str(due))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tz = stored_timezone(deadline.get("timezone"))
    try:
        return dt.astimezone(tz).date().isoformat()
    except OverflowError:
        # Year 1 west of UTC, or year 9999 east of it, falls outside the
        # dates Python can represent once shifted: read as no date.
        return None


def filing_timing(
    deadline: dict[str, Any],
    filing: dict[str, Any],
    set_on: Optional[str],
) -> Optional[str]:
    """Classify a filing against its deadline's due date.

    Returns ``"on_time"`` (docketed on or before the court-local due date:
    the model gets the filing date and the document), ``"late"`` (up to
    ``FILING_LATE_GRACE_DAYS`` after: the document and link only, no date),
    or ``None`` (later than that, before the deadline was set — ``set_on``,
    the date of the entry that created the row — or no usable dates: the
    model gets nothing for it).
    """
    due = due_local_date(deadline)
    filed = (filing.get("date_filed") or "")[:10]
    if not due or not filed:
        return None
    if set_on and filed < set_on:
        return None
    if filed <= due:
        return "on_time"
    try:
        days_late = (
            datetime.fromisoformat(filed).date() - datetime.fromisoformat(due).date()
        ).days
    except ValueError:
        return None
    return "late" if days_late <= FILING_LATE_GRACE_DAYS else None


def recorded_for_current_due(deadline: dict[str, Any]) -> bool:
    """True when the row's recorded filings were recorded for its CURRENT due
    date (``filed_for_due_at_utc`` on the same court-local day as
    ``due_at_utc``). An extension moves the due date, and the filing that met
    the old date didn't meet the new one, so it is no longer used. Compared
    by court-local day, so a time-only change (adding "by 5:00 PM" to a
    date-only deadline) keeps the filing. A list with no recorded date is
    not current."""
    recorded_for = deadline.get("filed_for_due_at_utc")
    if not recorded_for:
        return False
    current = due_local_date(deadline)
    return current is not None and current == due_local_date(
        dict(deadline, due_at_utc=recorded_for)
    )
