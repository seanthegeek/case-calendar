"""Per-case sync logic.

For each case we:
  1. Pull docket entries newer than the last seen ``date_modified``.
  2. Run the keyword pre-filter; skip irrelevant entries cheaply.
  3. For relevant entries, optionally pull the linked PDF plain-text from the
     RECAP API.
  4. Hand entry + known hearings to the LLM extractor.
  5. Apply the returned actions to the SQLite hearing store.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from . import llm, pdf, summary as summary_mod, url_validator
from .courtlistener import CourtListener
from .courts import tz_for
from .extractor import is_extractable
from .store import EntryFilingOrder, Store, compact_recap_documents

log = logging.getLogger(__name__)

# Verify pass: how far on either side of a hearing's own date to look for the
# entry that records its outcome (minute entry / verdict / transcript /
# judgment). The lookback absorbs the timezone skew between a hearing's UTC
# timestamp and a minute entry's court-local filing date; the forward window
# covers a judgment that lands days-to-weeks after a sentencing or trial.
_VERIFY_OUTCOME_LOOKBACK_DAYS = 2
_VERIFY_OUTCOME_WINDOW_DAYS = 45


@dataclass
class ExtraDocument:
    """A document the operator points the case-summary pipeline at directly.

    The case-summary pipeline normally finds primary documents + dispositions
    on each docket by walking CourtListener. When CourtListener / PACER is missing a
    document the public should be able to see — e.g. an indictment that was
    ordered unsealed but where entries 1-4 still show as missing in the API
    (see CourtListener bug #7345) — the operator lists the out-of-band URL
    here and the summary pipeline feeds the text to the LLM as a separate
    "extra documents" block, alongside whatever the normal pipeline found.

    The required ``note`` is trusted operator-supplied context: it describes
    what the document IS (e.g. "the unsealed indictment in S.D. Tex.
    4:23-cr-00523") and any necessary caveats (e.g. "bears SEALED stamps
    because it was filed under seal, but the seal has since been lifted").
    The note carries the meaning that a structural ``role`` field couldn't —
    real documents don't always slot cleanly into "pleading" vs
    "disposition", and the operator's natural-language description of what
    the document is and why it was added is the right primary signal.
    """

    docket: int  # which docket this document belongs to
    url: str  # PDF URL to fetch
    note: str  # required — trusted operator context shown to the LLM


@dataclass
class CaseConfig:
    case_id: str  # stable ID used as primary key in the store
    name: str  # human title
    dockets: list[int]
    calendar: str  # which output calendar this case belongs to

    extra_documents: list[ExtraDocument] = field(default_factory=list)
    """Out-of-band documents to feed into the case-summary LLM as a
    distinct supplementary block. Empty by default. Each entry is scoped
    to one ``docket`` id on this case and carries a required ``note``
    that describes what the document is and why it was added."""

    tags: list[str] = field(default_factory=list)
    """Topical labels (e.g. ``DPRK``, ``PRC``, ``ransomware``) used to
    group cases by theme. Rendered on each calendar event's description
    AND on the HTML index, where they double as click-to-filter chips
    against the global search."""


def fingerprint_entry(entry: dict[str, Any]) -> str:
    """Hash that changes when meaningful entry state changes.

    We include PDF availability and presence of extracted text so that an
    entry whose PDF was missing on a prior sync is re-processed once the
    PDF (or its OCR text) shows up.
    """
    parts = [
        entry.get("description") or "",
        entry.get("short_description") or "",
        entry.get("date_filed") or "",
    ]
    for rd in entry.get("recap_documents", []) or []:
        parts.append(rd.get("description") or "")
        parts.append(str(bool(rd.get("is_available"))))
        parts.append(str(bool(rd.get("is_sealed"))))
        parts.append("1" if (rd.get("plain_text") or "").strip() else "0")
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


# A pulled PDF is worth the cost when the on-docket text doesn't include the
# specifics. We only fetch when the entry looks like a hearing notice but its
# description is essentially empty.
_DETAIL_HINTS = re.compile(
    r"\b(\d{1,2}:\d{2}\s*(AM|PM)?|courtroom|judge|via\s+(zoom|teleconf|video))",
    re.IGNORECASE,
)

# CourtListener appends a clerk-side timestamp like "[Entered: 05/06/2026 01:51 PM]" or
# "(Entered: 05/06/2026)" to most docket-entry descriptions. The HH:MM there
# is when the clerk filed it, NEVER the hearing time. Without stripping it,
# _DETAIL_HINTS matches on every such entry and we skip the PDF that does
# carry the actual hearing time.
_ENTERED_FOOTER = re.compile(r"[\(\[]Entered:[^\)\]]*[\)\]]", re.IGNORECASE)

# Orders granting a *scheduling/hearing* motion are a trap: the brief
# description references the underlying motion only by docket position, so
# the substance — what kind of hearing was being requested — lives in the
# motion entry and the order's PDF, not in the order's text. Even when the
# order inlines a date+time (which would otherwise let _DETAIL_HINTS
# short-circuit the PDF fetch), we still need the PDF body because it
# typically lists ALL the dates the order set, including ones not echoed
# in the brief description (e.g. the CIPA conference itself).
#
# This pattern survives mainly to catch grant-a-scheduling-motion phrasings
# that DON'T carry the literal word "order" (e.g. a minute entry: "Minute
# Entry ... granting 47 Motion to Continue Trial"), which _IS_ORDER below
# wouldn't match. Entries that DO say "ORDER" are now caught by _IS_ORDER
# regardless of whether the granted motion is scheduling or substantive — we
# read every available order's PDF (see that rule for why).
_ORDER_GRANTS_SCHEDULING_MOTION = re.compile(
    r"\bgranting\b[^.]{0,80}?\bMotion\s+"
    r"(?:for\s+Hearing|for\s+Continuance|for\s+Status\s+Conference|"
    r"to\s+(?:Continue|Reschedule|Vacate|Set|Schedule|Adjourn))",
    re.IGNORECASE,
)

# Orders / stipulations that SET a trial date or a briefing / hearing schedule
# are the same trap as a granted scheduling motion: the operative dates live in
# the document — typically a TABLE under backward-looking "WHEREAS" prose — not
# in the one-line docket description, which usually names only the signing judge
# (tripping the _DETAIL_HINTS "judge" hint, so the PDF would otherwise be
# skipped) and the stipulation by docket position. Force the PDF fetch so the
# extractor sees the actual schedule. (Canonical: us-v-ding doc 55, "ORDER ...
# granting ... Stipulation Setting Trial Date and Briefing Schedules".)
_SETS_SCHEDULE = re.compile(
    r"\bscheduling\s+order\b"
    r"|\b(?:setting|re-?setting|amend(?:ing|ed)|modif(?:ying|ied)|adopting)\b"
    r"[^.]{0,40}?\b(?:trial\s+date|(?:briefing|hearing|pretrial|case)\s+schedul)"
    r"|\bstipulation\b[^.]{0,80}?\b(?:trial\s+date|(?:briefing|hearing)\s+schedul|scheduling)"
    r"|\btrial\s+date\s+and\s+(?:briefing|hearing|pretrial)\s+schedul",
    re.IGNORECASE,
)

# A transcript document, a transcript-purchase ORDER, or a transcript filing
# notice. None carries forward-looking scheduling: a transcript is a verbatim
# record of testimony (often hundreds of OCR-heavy pages), a transcript order is
# a private purchase request (IGNORE per the prompt), and the held-date,
# redaction-request deadline, and public-release deadline a transcript implies
# all live in the docket DESCRIPTION, never the body. Checked FIRST in
# _needs_pdf so it overrides the general read-every-order rule below — a
# "TRANSCRIPT ORDER ..." entry contains the word "order" and would otherwise
# force a pointless, expensive fetch of the transcript itself.
_TRANSCRIPT_DOC = re.compile(
    r"\btranscript\s+order\b"
    r"|\border\s+for\s+transcript\b"
    r"|\btranscript\s+of\s+[^.\n]*?\bproceedings?\b"
    r"|\b(?:official|corrected|amended|redacted|rough)\s+transcript\b"
    r"|\bnotice\s+of\s+filing\s+of\s+(?:official\s+)?transcript\b"
    r"|\btranscript\s+filed\b",
    re.IGNORECASE,
)

# Any order / endorsement document. An order is the entry class whose operative
# dates most often live ONLY in the PDF — a scheduling table under backward-
# looking "WHEREAS" prose, or follow-on deadlines a ruling sets — while the
# one-line docket description names just the signing judge (which trips
# _DETAIL_HINTS and would otherwise suppress the fetch). Some clerks (e.g.
# N.D. Cal. on us-v-ding) set multiple deadlines in the order body that the
# description never echoes, so we read the PDF of every available order rather
# than trust the one-line description to be complete. Only orders that already
# passed the hearing/deadline pre-filter reach _needs_pdf, so this never fetches
# a purely substantive ruling that carries no scheduling vocabulary at all.
# Storage GETs don't spend the CourtListener API quota and the LLM call happens
# regardless, so the marginal cost is bandwidth plus a few input tokens.
_IS_ORDER = re.compile(r"\border\b|\bendors(?:ed|ement)\b", re.IGNORECASE)

# Cross-reference pattern: PACER-style "ORDER granting 65 Motion ..." or
# "DENYING 42 Motion" or just "see [12]". The verb tells us this is a
# reference to another docket entry we may have already seen; the bare
# number is the docket-position number (entries.entry_number). We only
# resolve refs we've already stored, so this is purely a context boost
# at the LLM call — no extra CourtListener traffic.
_DOCKET_REF = re.compile(
    r"\b(?:granting|denying|grants|denies|granted|denied|ruling\s+on|"
    r"see|re|response\s+to)\s+(?:in\s+part\s+)?(?:\[)?(\d{1,4})(?:\])?\b",
    re.IGNORECASE,
)


def _extract_docket_refs(entry: dict[str, Any]) -> list[int]:
    """Pull docket-position numbers referenced by this entry's description.

    Returns a deduplicated list of integers. We strip the "(Entered: ...)"
    footer first so a clerk timestamp's day-of-month doesn't get parsed as
    a referenced motion.
    """
    desc = (
        (entry.get("description") or "") + " " + (entry.get("short_description") or "")
    )
    desc = _ENTERED_FOOTER.sub("", desc)
    seen: list[int] = []
    for m in _DOCKET_REF.finditer(desc):
        n = int(m.group(1))
        if n not in seen:
            seen.append(n)
    return seen


def _needs_pdf(entry: dict[str, Any]) -> bool:
    desc = (
        (entry.get("description") or "") + " " + (entry.get("short_description") or "")
    )
    desc = _ENTERED_FOOTER.sub("", desc)
    # Transcripts carry no scheduling — never spend a fetch on the body. Checked
    # first so a "TRANSCRIPT ORDER" doesn't trip the read-every-order rule below.
    if _TRANSCRIPT_DOC.search(desc):
        return False
    if _ORDER_GRANTS_SCHEDULING_MOTION.search(desc):
        return True
    if _SETS_SCHEDULE.search(desc):
        return True
    # An order's operative dates often live only in the PDF (a schedule table, or
    # follow-on deadlines a ruling sets) and aren't echoed in the one-line
    # description, so read it even when the description names a hearing time or
    # the signing judge. _maybe_fetch_pdfs still no-ops when nothing is fetchable.
    if _IS_ORDER.search(desc):
        return True
    if _DETAIL_HINTS.search(desc):
        return False
    # No specific details inline — go fetch the PDFs.
    return True


def _is_fetchable(rd: dict[str, Any]) -> bool:
    """True if this recap_document points at a real PDF we could pull text from.

    Paperless orders, minute entries, and entries whose document hasn't been
    contributed to RECAP yet all show up as recap_documents with
    ``is_available: false`` and no ``filepath_local`` / ``filepath_ia``.
    They have no body to fetch — only a description in the docket text — so
    we should never try to download them.
    """
    if rd.get("is_sealed"):
        return False
    # CourtListener-extracted plain_text is itself a fetchable source.
    if (rd.get("plain_text") or "").strip():
        return True
    if not rd.get("is_available"):
        return False
    return bool(rd.get("filepath_local") or rd.get("filepath_ia"))


def is_pending_enrichment(entry: dict[str, Any]) -> bool:
    """True if the entry has no readable body yet but a document that could
    still arrive — the placeholder shape a docket-alert webhook delivers at
    entry creation.

    Concretely: the entry's own ``description`` is empty AND it carries at
    least one unsealed ``recap_document`` whose text we don't have yet
    (``is_available`` false, ``plain_text`` empty). The substance lives in a
    document CourtListener hasn't made available, so re-fetching later —
    once the upload / text extraction lands — is what surfaces it. This is
    the us-v-kejia-wang #42 shape: an endorsed order delivered as a stub
    (``description=""``, an ``is_available=False`` doc) whose text only
    appeared upstream afterward, with no second webhook to deliver it
    (CourtListener re-fires an *email* alert on such an update but not a
    webhook — reported upstream as CourtListener issue #7423).

    Deliberately tight. An entry whose ``description`` already carries the
    order text (a paperless electronic order) is NOT pending — its
    recap_document may be permanently ``is_available=False`` and there is
    nothing to enrich. The empty-body guard is exactly what separates the
    two, and without it the predicate matches every paperless order ever
    stored. The age cutoff that bounds the reconcile sweep lives in the
    caller (``filed_after``), not here.
    """
    if (entry.get("description") or "").strip():
        return False
    for rd in entry.get("recap_documents") or []:
        if rd.get("is_sealed"):
            continue
        if rd.get("is_available"):
            continue
        if (rd.get("plain_text") or "").strip():
            continue
        return True
    return False


# Docket text that says the entry has no document at all — the court entered
# it as text only, so there is no PDF for anyone to buy and re-checking it
# would only spend CourtListener requests. Every phrasing is verbatim from
# entries in this project's store: "PAPERLESS ORDER" / "PAPERLESS Minute
# Entry" (S.D. Fla., D. Md.); "(no document attached)" (S.D. Cal.); "THERE IS
# NO PDF DOCUMENT ASSOCIATED WITH THIS ENTRY" (C.D. Cal.); "(This is a
# text-only entry generated by the court. There is no document associated
# with this entry.)" (N.D. Cal.); "TEXT ONLY ENTRY" (C.D. Cal., S.D. Ind.);
# "(by docket text only)" (N.D. Ga.); "TEXT ORDER" (E.D.N.C., 9th Cir.);
# "ELECTRONIC ORDER" and "Electronic Clerk's Notes" (D. Mass.). "Minute
# Entry" is deliberately absent — some courts attach a PDF to those.
_NO_DOCUMENT_RE = re.compile(
    r"""\b(?:
        paperless
        | text[\s-]only
        | text\s+order
        | electronic\s+order
        | electronic\s+clerk['’]?s\s+notes
        | no\s+(?:pdf\s+)?document\s+(?:is\s+)?(?:attached|associated)
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)


def is_pending_document(entry: dict[str, Any]) -> bool:
    """True if the entry is one the case summary reads, its docket text is
    already filled in, and its main document isn't on RECAP yet.

    The companion to :func:`is_pending_enrichment` for entries that body
    guard deliberately excludes. A primary document or ruling (see
    :func:`summary.is_summary_document`) can carry its full docket text from
    the start while its PDF only becomes available later, when someone buys
    it from PACER. No webhook announces the purchase (CourtListener issue
    #7423), so without a re-check the store keeps ``is_available=False``
    forever, the summary is never regenerated, and the document it
    describes is never linked. The Anthropic v. Department of War shape:
    D.C. Cir. 26-1049 entry 1208891909 ("OPINION ... for the Court by Judge
    Katsas, DISSENTING OPINION ... by Judge Henderson") was stored
    unavailable on 09-25 and bought into RECAP afterward.

    Only the main document (no ``attachment_number``) counts: it is the
    one the summary reads and links. Sealed documents are skipped for the
    same reason as in :func:`is_pending_enrichment`, and so is any entry
    whose docket text says it has no document (paperless / text-only — see
    :data:`_NO_DOCUMENT_RE`): its whole substance is already in the
    description, and there is no PDF that could ever become available.
    """
    description = (entry.get("description") or "").strip()
    if not description or _NO_DOCUMENT_RE.search(description):
        return False
    if not summary_mod.is_summary_document(entry):
        return False
    for rd in entry.get("recap_documents") or []:
        if rd.get("attachment_number"):
            continue
        if rd.get("is_sealed") or rd.get("is_available"):
            continue
        if (rd.get("plain_text") or "").strip():
            continue
        return True
    return False


# Floor on the re-check interval for :func:`is_recheck_due`, so an entry
# stored minutes after it was filed isn't re-fetched on every reconcile run.
_MIN_RECHECK_INTERVAL = timedelta(hours=1)


def _parse_utc(value: str) -> datetime:
    """Parse an ISO date or datetime; a bare date is midnight UTC, and a
    datetime without an offset is read as UTC. Raises ``ValueError``."""
    if len(value) == 10:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_recheck_due(
    started: Optional[str], last_checked: Optional[str], now: datetime
) -> bool:
    """True when a reconcile candidate is due for another re-check.

    The wait before the next check equals the entry's age at its last check
    (never less than :data:`_MIN_RECHECK_INTERVAL`), so the interval doubles
    each time: an entry first checked 6 hours after ``started`` is re-checked
    at roughly 12h, 24h, 48h, ... instead of on every hourly reconcile run.
    ``started`` is when the entry's clock starts — the pending-document sweep
    passes ``date_filed`` (a bare date, read as midnight UTC), the
    placeholder sweep passes the entry's ``date_modified`` timestamp so a
    fresh stub is still re-checked about an hour after it arrives. Without
    the backoff, every pending entry costs one CourtListener request per run:
    on 2026-10-07, five placeholder stubs that never filled in (E.D.N.Y.
    1:23-cr-00324 and 1:25-cr-00381, C.D. Cal. 2:25-cv-04631) were fetched
    about 27 times each in 24 hours — nearly the whole 125-request daily
    budget. A missing or unparseable timestamp is treated as due, so a bad
    value costs one request rather than hiding the entry forever.
    """
    if not started or not last_checked:
        return True
    try:
        start = _parse_utc(started)
        last = _parse_utc(last_checked)
    except ValueError:
        return True
    wait = max(last - start, _MIN_RECHECK_INTERVAL)
    return now - last >= wait


def _validate_action_dial_in(action: dict[str, Any]) -> None:
    """Verify action.dial_in resolves; on failure move it to notes.

    LLM URL extraction occasionally swallows trailing prose into the URL when
    the source text has no separator. We do a one-step parent-path repair;
    if that fails too, we keep the broken text accessible to the human reader
    by appending it to ``notes`` and clearing ``dial_in``.
    """
    original = (action.get("dial_in") or "").strip()
    if not original:
        return
    repaired = url_validator.validate_url(original)
    if repaired == original:
        return
    if repaired:
        action["dial_in"] = repaired
        return
    # Validation failed entirely — preserve the URL text in notes so a human
    # can salvage it.
    addendum = f"Dial-in (unverified): {original}"
    existing_notes = action.get("notes")
    action["notes"] = f"{existing_notes}\n\n{addendum}" if existing_notes else addendum
    action["dial_in"] = None


# Action-category coercion mappings. The LLM occasionally picks a hearing
# action type for a deadline-shaped payload (e.g. ``UPDATE_DETAILS`` with
# ``deadline_key`` on the us-v-ding 2025-07-11 government status-report
# reiteration) or vice versa. The KEY is the more specific signal — the
# model had to know about that exact row to use its key — so we trust the
# key and coerce the type to its other-category equivalent. There's no
# ``UPDATE_DETAILS_DEADLINE``: deadlines have a much simpler shape (no
# judge, courtroom, dial-in to update), so a RESCHEDULE_DEADLINE with the
# same date covers the same intent.
_HEARING_TO_DEADLINE_TYPE: dict[str, str] = {
    "ADD_HEARING": "ADD_DEADLINE",
    "RESCHEDULE_HEARING": "RESCHEDULE_DEADLINE",
    "UPDATE_DETAILS": "RESCHEDULE_DEADLINE",
    "CANCEL_HEARING": "CANCEL_DEADLINE",
    "MARK_HELD": "MARK_FILED",
}
_DEADLINE_TO_HEARING_TYPE: dict[str, str] = {
    "ADD_DEADLINE": "ADD_HEARING",
    "RESCHEDULE_DEADLINE": "RESCHEDULE_HEARING",
    "CANCEL_DEADLINE": "CANCEL_HEARING",
    "MARK_FILED": "MARK_HELD",
}


def _normalize_action_category(action: dict[str, Any]) -> dict[str, Any]:
    """Coerce hearing/deadline type-vs-key mismatches.

    The LLM sometimes picks an action type for the wrong category but
    still uses the right kind of KEY for the row it meant to touch. We
    trust the key (it's specific evidence the model knew about that
    exact row) and rewrite the type to match. Returns a NEW dict when
    a coercion fires so the caller's action list isn't mutated under
    them; returns the input unchanged otherwise. Logs at INFO so the
    prompt-violation rate stays visible without spamming WARN.

    Pairs with the deadline portion of ``llm.SYSTEM_PROMPT`` telling the
    model that ``UPDATE_DETAILS`` is hearings-only — this is the belt-and-
    suspenders downstream.
    """
    atype = (action.get("type") or "").upper()
    if not atype:
        return action
    has_hearing_key = bool(action.get("hearing_key"))
    has_deadline_key = bool(action.get("deadline_key"))

    if atype in _HEARING_TO_DEADLINE_TYPE and has_deadline_key and not has_hearing_key:
        coerced = _HEARING_TO_DEADLINE_TYPE[atype]
        log.info(
            "coerced hearing action %s -> %s (had deadline_key=%r, no hearing_key)",
            atype,
            coerced,
            action.get("deadline_key"),
        )
        out = dict(action)
        out["type"] = coerced
        return out

    if atype in _DEADLINE_TO_HEARING_TYPE and has_hearing_key and not has_deadline_key:
        coerced = _DEADLINE_TO_HEARING_TYPE[atype]
        log.info(
            "coerced deadline action %s -> %s (had hearing_key=%r, no deadline_key)",
            atype,
            coerced,
            action.get("hearing_key"),
        )
        out = dict(action)
        out["type"] = coerced
        return out

    return action


def _local_to_utc(
    date_str: Optional[str], time_str: Optional[str], tz: str
) -> Optional[str]:
    # Untrusted LLM output: ``local_date`` / ``local_time`` are typed as strings
    # in the schema, but a weak model occasionally emits a non-string — llama3.2
    # wrote ``local_date`` as the integer ``2024``, which crashed the ``.strip()``
    # below with ``AttributeError: 'int' object has no attribute 'strip'``. A
    # non-string date is malformed, so store the row date-less; a non-string time
    # is treated as no-time. Same safe degrade as the ``"null"`` / ``"none"``
    # handling just below — never let untrusted output crash the pipeline.
    if date_str is not None and not isinstance(date_str, str):
        return None
    if time_str is not None and not isinstance(time_str, str):
        time_str = None
    # Some LLMs emit the literal string ``"null"`` / ``"None"`` for a missing
    # date instead of JSON null — observed on a conditional ADD_DEADLINE where
    # the model wrote ``"local_date": "null"`` and crashed the column with
    # ``ValueError: Invalid isoformat string: 'nullT16:00'`` (the date-side
    # twin of the ``local_time`` "null" case handled just below). Treat those
    # as a missing date so the row is stored date-less — the same end state as
    # a conditional deadline — rather than letting them reach ``fromisoformat``.
    if not date_str or date_str.strip().lower() in ("null", "none"):
        return None
    # The schema says ``local_time`` is ``"HH:MM" | null`` but some LLMs
    # occasionally emit the literal string ``"null"`` (or ``"None"``) when
    # they would otherwise emit no time — gpt-5.4-mini did this on a
    # verify-pass response and crashed the column with
    # ``ValueError: Invalid isoformat string: '2026-01-07Tnull'``.
    # Treat those as no-time (date-only) rather than letting them through
    # to ``fromisoformat``.
    if time_str and time_str.strip().lower() in ("null", "none", ""):
        time_str = None
    # The model can emit a syntactically-plausible but calendar-INVALID date or
    # time — e.g. "2023-03-34" (day out of range), which crashed a real sync via
    # an uncaught ``ValueError: day is out of range for month`` out of
    # ``_apply_deadline_action`` (the build-comparison replay only survived
    # because it wraps each entry in its own try/except). Parse defensively: on a
    # bad time, fall back to date-only (midnight local — the calendar layer turns
    # this into an all-day event); on a bad date, store the row date-less (the
    # same end state as the null-date case above) rather than letting the
    # exception abort the case sync or 500 a webhook on every retry.
    iso = f"{date_str}T{time_str}" if time_str else f"{date_str}T00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        if time_str:
            try:
                dt = datetime.fromisoformat(f"{date_str}T00:00")
            except ValueError:
                log.warning(
                    "unparseable local date %r (time %r); storing date-less",
                    date_str,
                    time_str,
                )
                return None
            log.warning(
                "unparseable local time %r for date %r; storing date-only",
                time_str,
                date_str,
            )
        else:
            log.warning("unparseable local date %r; storing date-less", date_str)
            return None
    dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc).isoformat()


# Filing deadlines without an explicit clock time fire at 4 PM court time —
# the hour most federal clerk's offices close (the sampled districts close at
# 4:00 PM almost uniformly; e-filing itself runs to midnight under FRCP
# 6(a)(4)). A 4 PM anchor lands the reminder as close to when a filing would
# actually hit the docket as possible, so the watcher can check PACER right
# then (and still has the evening to follow up if it isn't on RECAP yet)
# rather than getting a midnight alert nobody acts on.
DEADLINE_DEFAULT_LOCAL_TIME = "16:00"


def _deadline_local_to_utc(
    date_str: Optional[str], time_str: Optional[str], tz: str
) -> Optional[str]:
    """Same as _local_to_utc but defaults missing times to 16:00 court-local
    rather than midnight. Used by the deadline path so the stored UTC
    timestamp already reflects the clerk's-office-close anchor."""
    # Normalize the same way ``_local_to_utc`` does — the literal
    # ``"null"`` / ``"None"`` strings are treated as missing so the
    # 16:00 default fires instead of crashing in ``fromisoformat``.
    if time_str and time_str.strip().lower() in ("null", "none", ""):
        time_str = None
    return _local_to_utc(date_str, time_str or DEADLINE_DEFAULT_LOCAL_TIME, tz)


def _local_day(due_at_utc: str, tz: str) -> str:
    """The court-local calendar day (``YYYY-MM-DD``) of a stored UTC due
    timestamp."""
    return (
        datetime.fromisoformat(due_at_utc).astimezone(ZoneInfo(tz)).date().isoformat()
    )


def _same_due_day(old_due: Optional[str], new_due: Optional[str], tz: str) -> bool:
    """True when two stored due timestamps fall on the same court-local day
    in ``tz``, or are both absent (a conditional deadline with no date).

    Identical values are equal without a timezone lookup, so a re-add that
    leaves the date alone (a RESCHEDULE with no ``local_date``) never parses
    the row's stored timezone.
    """
    if old_due == new_due:
        return True
    if not old_due or not new_due:
        return False
    return _local_day(old_due, tz) == _local_day(new_due, tz)


def _status_after_readd(
    existing: dict[str, Any],
    new_due_at_utc: Optional[str],
    tz: str,
    *,
    keep_cancelled: bool,
) -> str:
    """Status a deadline row takes when an ADD / RESCHEDULE action lands on
    an existing row.

    - ``met`` stays met when the court-local due day is unchanged (or the
      row and the action both have no date); a new time on that day is
      saved and the row stays met.
    - ``passed`` stays passed only when the due timestamp is exactly
      unchanged; any other change, even a new time on the same day, goes
      back to ``pending``.
    - ``cancelled`` stays cancelled only when ``keep_cancelled`` (the entry
      is being re-read and did not itself cancel the row earlier in this
      same read) and the day is unchanged; otherwise the action revives it
      to ``pending``.
    - Anything else becomes ``pending``.

    ``tz`` must be the timezone the new date was converted with, so both
    days are read in the same zone.
    """
    status = existing.get("status") or "pending"
    old_due = existing.get("due_at_utc")
    if status == "passed":
        return "passed" if new_due_at_utc == old_due else "pending"
    if status not in ("met", "cancelled"):
        return "pending"
    if not _same_due_day(old_due, new_due_at_utc, tz):
        return "pending"
    if status == "cancelled" and not keep_cancelled:
        return "pending"
    return status


def _filed_later(a: EntryFilingOrder, b: EntryFilingOrder) -> bool:
    """True when the court certainly filed entry ``a`` after entry ``b``.

    A later ``date_filed`` decides. On the same day the PACER entry number
    decides, but only between entries of the same PACER docket (the same
    CourtListener docket id, or the same docket number and court when
    CourtListener split one PACER docket across several ids), because each
    PACER docket numbers its own entries. Anything else — a missing date, a same-day pair on
    different dockets, a missing entry number — is not known to be later.
    """
    if not a["date_filed"] or not b["date_filed"]:
        return False
    if a["date_filed"] != b["date_filed"]:
        return a["date_filed"] > b["date_filed"]
    if a["entry_number"] is None or b["entry_number"] is None:
        return False
    same_docket = a["docket_id"] == b["docket_id"] or (
        bool(a["docket_number"] and a["court_id"])
        and (a["docket_number"], a["court_id"]) == (b["docket_number"], b["court_id"])
    )
    return same_docket and a["entry_number"] > b["entry_number"]


@dataclass
class _DeadlinePass:
    """What one entry's deadline actions have decided so far within a
    single ``process_entry`` call, keyed by ``deadline_key``.

    The first action on a key records whether the entry was ALREADY one of
    the row's source entries (a re-read) and, if so, which later source
    entry supersedes it. Later actions on the same key reuse that answer,
    so the entry's own first action — which adds it to the row's sources —
    cannot turn its second action into a "re-read".
    """

    reread: dict[str, bool] = field(default_factory=dict)
    superseded_by: dict[str, Optional[int]] = field(default_factory=dict)
    # Keys this entry cancelled earlier in this same call: an ADD /
    # RESCHEDULE that follows ("vacated and reset for the same day") revives
    # the row rather than leaving it cancelled.
    cancelled: set[str] = field(default_factory=set)


def _append_audit_line(
    existing_audit: Optional[str],
    source: str,
    note: str,
) -> str:
    """Append a new ``[<source>]`` audit line to a row's existing audit_notes.

    ``source`` is the writer tag ("verify-pass" or "dedupe") that lets a
    future reader (or a future migration) tell which audit pass wrote the
    line. Audit paragraphs are separated by blank lines so they stay
    readable when concatenated over multiple sync runs. Note: this column
    is NEVER fed back to any LLM call — see the verify-pass user message
    builders in ``llm.py``.
    """
    line = f"[{source}] {note}".strip()
    if not existing_audit:
        return line
    return f"{existing_audit.rstrip()}\n\n{line}"


def _mark_held_date_matches(
    action: dict[str, Any], existing: dict[str, Any], tolerance_days: int = 2
) -> bool:
    """True if a MARK_HELD action's date is close enough to the existing hearing.

    Returns True when:
    - the action carries no local_date (older LLM responses; trust the match)
    - the existing hearing has no starts_at_utc (we have no date to compare)
    - the dates are within ``tolerance_days`` of each other

    A 2-day window covers same-week reschedules where the minute entry might
    be filed a day or two after the hearing; anything wider is almost certainly
    the LLM stapling a held proceeding onto the wrong logical hearing.

    The action's ``local_date`` is a court-local date, so the hearing's
    ``starts_at_utc`` is converted to its own ``timezone`` before the dates
    are compared — a 2 p.m. Honolulu hearing is stored on the NEXT UTC day,
    and comparing UTC dates would shift the window by a day. Falls back to
    the UTC date when the row has no timezone or an unknown one.
    """
    action_date_str = action.get("local_date")
    existing_starts = existing.get("starts_at_utc")
    if not action_date_str or not existing_starts:
        return True
    try:
        from datetime import date

        existing_dt = datetime.fromisoformat(existing_starts)
        action_date = date.fromisoformat(action_date_str)
    except (ValueError, TypeError):
        return True
    if existing_dt.tzinfo is None:
        existing_dt = existing_dt.replace(tzinfo=timezone.utc)
    try:
        existing_date = existing_dt.astimezone(
            ZoneInfo(existing.get("timezone") or "UTC")
        ).date()
    except (ZoneInfoNotFoundError, ValueError):
        existing_date = existing_dt.date()
    return abs((existing_date - action_date).days) <= tolerance_days


# A docket entry that RECORDS a proceeding that already happened — a minute
# entry / minute order / "minutes of", an electronic clerk's-notes entry, or a
# transcript "of proceedings held" — is the authoritative account of what
# occurred at the hearing. A PRE-HEARING administrative notice (clerk's notice
# of Zoom access / courtroom change / scheduling) sets the hearing up but says
# nothing about what happened at it. The regexes below let the notes-selection
# rules prefer the proceeding record over the setup notice. Without this,
# MARK_HELD preserved whatever notes were last written (often the setup notice)
# and a dedupe MERGE_INTO kept the canonical row's notes regardless of which
# sibling actually described the proceeding — so a calendar description could
# freeze at "Clerk's notice providing Zoom access information" even after the
# docket recorded the argument (the anthropic-v-dow pi-motion-hearing
# regression).
#
# Two false-positive traps the patterns deliberately avoid:
#   - The standard clerk's-notice Zoom boilerplate ("...access to court
#     proceedings held BY telephone or videoconference are reminded...") would
#     match a bare "proceedings held", wrongly tagging a scheduling notice as a
#     record. So the "proceedings held" alternative requires "held BEFORE" or
#     "held ON <date>" — a record's phrasing, not the boilerplate's "held by".
#   - A bare "transcript order" / "order for transcript" is a private purchase
#     request, not a record, so the transcript alternative requires the
#     "...proceedings held" tail.
_PROCEEDING_RECORD_RE = re.compile(
    r"minute entry"
    r"|minute order"
    r"|minutes of"
    r"|clerk'?s? notes"
    r"|transcript\s+of\s+(?:[a-z ]*?\s)?proceedings?\s+held"
    r"|proceedings?\s+(?:were\s+)?held\s+(?:before|on)\b"
    r"|held\s+before"
    r"|stated\s+appearances"
    r"|under\s+submission",
    re.IGNORECASE,
)

# A transcript FILING also records a proceeding, but its text is filing
# logistics (court reporter, redaction-request and release deadlines), so it
# ranks BELOW a substantive minute-entry/clerk's-notes record when both are
# available for the same hearing — see _proceeding_record_rank.
_TRANSCRIPT_RECORD_RE = re.compile(
    r"transcript\s+of\s+(?:[a-z ]*?\s)?proceedings?\s+held",
    re.IGNORECASE,
)

_ADMIN_NOTICE_RE = re.compile(
    r"clerk'?s? notice"
    r"|notice\s+(?:re|of)\b"
    r"|zoom\s+(?:access|webinar|information|link)"
    r"|providing\s+zoom"
    r"|courtroom\s+change"
    r"|audio\s+observation"
    r"|access\s+information",
    re.IGNORECASE,
)


def _describes_proceeding(text: Optional[str]) -> bool:
    """True when ``text`` reads like the RECORD of a held proceeding."""
    return bool(text) and bool(_PROCEEDING_RECORD_RE.search(text))


def _proceeding_record_rank(text: Optional[str]) -> int:
    """Selection rank among proceeding records — lower is better.

    0 = a substantive account (minute entry / clerk's notes), 1 = a transcript
    filing (whose text is filing logistics). When a hearing has both kinds of
    record among its sources, the substantive one is the better description, so
    callers sort by ``(rank, -length)``.
    """
    return 1 if (text and _TRANSCRIPT_RECORD_RE.search(text)) else 0


# The end date of a Speedy Trial Act excluded period, as clerks docket it:
# "Time excluded from 5/19/2026 until 10/31/2026" (us-v-schmitz #11),
# "excludable delay ... through 10/31/2026".
_SPEEDY_TRIAL_EXCLUSION_END_RE = re.compile(
    r"\bexclu(?:ded|dable)\b[^.;]{0,80}?\b(?:until|through|thru|to)\s+"
    r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\b",
    re.IGNORECASE,
)
# A deadline key / title that describes the trial clock itself rather than a
# filing ("speedy-trial-continuance-schmitz").
_SPEEDY_TRIAL_DEADLINE_NAME_RE = re.compile(
    r"speedy|exclu(?:ded|dable|sion)|continuance", re.IGNORECASE
)
# ...unless it also names something a party files — a "Speedy Trial
# Statement" (us-v-ding has one) or a "Motion for Continuance" is a real
# obligation even when it falls on the excluded period's end date.
_FILING_DEADLINE_NAME_RE = re.compile(
    r"statement|motion|brief|response|reply|opposition|memorand|filing|"
    r"notice|report|declaration|letter|submission|objection|proposed",
    re.IGNORECASE,
)


def _is_speedy_trial_exclusion_end(
    entry: dict[str, Any], action: dict[str, Any]
) -> bool:
    """True when a deadline action is really the end of a Speedy Trial Act
    excluded period — a stretch that doesn't count toward the trial clock,
    not something any party must file or do.

    A June 2026 extraction turned us-v-schmitz's "Time excluded from 5/19/2026
    until 10/31/2026" into a pending "Speedy Trial Continuance" deadline, which
    the case summary then reported as a deadline. A prompt rule against it
    changed the extractor's output on that same order (it split the order's
    real 30-day deadline into two half-formed actions), so this is a
    deterministic check instead. Both conditions must hold, so a real filing
    deadline the court sets on the exclusion's end date — courts often exclude
    time up to the next scheduled event — is kept: the date matches an
    excluded period's end stated in the entry, AND the deadline's key or title
    names the trial clock ("speedy", "excluded", "continuance") without
    naming a filing ("statement", "motion", "brief", ...).
    """
    local_date = action.get("local_date")
    if not local_date:
        return False
    name = f"{action.get('deadline_key') or ''} {action.get('title') or ''}"
    if not _SPEEDY_TRIAL_DEADLINE_NAME_RE.search(name):
        return False
    if _FILING_DEADLINE_NAME_RE.search(name):
        return False
    text = f"{entry.get('description') or ''} {entry.get('short_description') or ''}"
    for m in _SPEEDY_TRIAL_EXCLUSION_END_RE.finditer(text):
        month, day, year = (int(g) for g in m.groups())
        if year < 100:
            year += 2000
        if f"{year:04d}-{month:02d}-{day:02d}" == local_date:
            return True
    return False


def _is_admin_notice(text: Optional[str]) -> bool:
    """True when ``text`` reads like a pre-hearing administrative notice.

    A proceeding record can itself mention "clerk's notes", so the record
    check wins — text that describes what happened is never treated as a mere
    setup notice.
    """
    return (
        bool(text)
        and bool(_ADMIN_NOTICE_RE.search(text))
        and not _describes_proceeding(text)
    )


def _entry_records_proceeding(entry: dict[str, Any]) -> bool:
    """True when the docket ENTRY is the record of a held proceeding.

    Covers minute entries, electronic clerk's notes, and transcripts of
    proceedings held — the entries whose own text describes what happened at a
    hearing, as opposed to a notice that merely scheduled or set it up.
    """
    parts = [entry.get("description"), entry.get("short_description")]
    parts.extend(rd.get("description") for rd in (entry.get("recap_documents") or []))
    text = " | ".join(p for p in parts if p)
    return _describes_proceeding(text)


def _best_proceeding_notes(
    target: dict[str, Any],
    cluster: list[dict[str, Any]],
    key_field: str = "hearing_key",
) -> Optional[str]:
    """Choose the most informative notes for a dedupe survivor.

    The dedupe MERGE_INTO target is chosen by key descriptiveness / source
    count, which is unrelated to which row actually describes the proceeding.
    When the target's notes do NOT record the proceeding but an absorbed
    sibling's do, return that sibling's notes so the surviving row carries the
    account of what happened rather than the survivor's setup notice. Returns
    ``None`` to leave the target's notes unchanged — either the target already
    records the proceeding, or no sibling describes it any better.
    """
    if _describes_proceeding(target.get("notes")):
        return None
    target_key = target.get(key_field)
    candidates = [
        h
        for h in cluster
        if h.get(key_field) != target_key and _describes_proceeding(h.get("notes"))
    ]
    if not candidates:
        return None
    # Prefer a substantive record over a transcript filing; then the richest
    # description; stable tie-break on the row key.
    best = min(
        candidates,
        key=lambda h: (
            _proceeding_record_rank(h.get("notes")),
            -len(h.get("notes") or ""),
            h.get(key_field) or "",
        ),
    )
    return best.get("notes")


# A trailing "-<digits>" on a hearing_key. It is a key-drift artifact ONLY when
# the suffix-free base is ALSO present in the same dedupe cluster (the cross-
# record / vocabulary drift the sweeps collapse). A lone trailing number is
# usually MEANINGFUL (sequential status conferences, trial days), so we never
# strip it outside a base/base-N pairing.
_DRIFT_SUFFIX_RE = re.compile(r"-\d+$")


def _drift_base(key: Optional[str]) -> Optional[str]:
    """The suffix-free base of a ``base-<digits>`` key, else None."""
    if not key:
        return None
    m = _DRIFT_SUFFIX_RE.search(key)
    return key[: m.start()] if m else None


def _canonical_drift_key(keys: list[str]) -> Optional[str]:
    """The canonical survivor key when a cluster holds both ``base`` and
    ``base-<digits>``.

    Returns the suffix-free ``base`` — the ``-<digits>`` row is the drift
    artifact. Returns None when no base/base-N pair is present, so a meaningful
    trailing number (which never shares a same-slot cluster with its own base)
    is left to the caller's normal survivor selection.
    """
    keyset = set(keys)
    bases = [b for k in keys if (b := _drift_base(k)) and b in keyset]
    # Shortest base wins on the rare nested case (base, base-2, base-2-3).
    return min(bases, key=lambda b: (len(b), b)) if bases else None


def _key_to_title(key: Optional[str]) -> str:
    """The fallback title derived from a hearing key: kebab → Title Case.

    Mirrors the ``key.replace("-", " ").title()`` fallback used wherever the
    LLM omits an explicit title.
    """
    return (key or "").replace("-", " ").title()


# Generic proceeding / structural words that appear in hearing keys, used ONLY
# to tell a defendant-name token apart from the proceeding-type words around it
# so a fallback title can drop a redundant defendant name on a single-defendant
# docket (the prompt's own "append the defendant ONLY when multi-defendant"
# rule — llm.py SYSTEM_PROMPT "--- Titles ---"). Hearing keys follow the
# prompt's "defendant lastname + hearing type" convention.
#
# SAFETY: a word wrongly PRESENT could strip a real defendant name, so this set
# holds only words that are unambiguous court-proceeding vocabulary, never
# plausible surnames. But a word MISSING is NOT harmless: an unrecognized
# proceeding word is counted as a defendant-name token by
# `_case_defendant_names`, which both biases a case toward "multi-defendant"
# (the conservative direction — no wrong strip) AND makes
# `_fallback_hearing_title` pull that word into the NAME half of the
# "<Type> - <Name>" rendering, reordering it out of the proceeding type. That
# scramble is how the key `waiver-of-indictment-zheng` rendered as
# "Of Indictment - Waiver Zheng" (the us-v-zheng-et-al row) while "waiver" was
# absent here — fixed by adding the word. So missing proceeding vocabulary is a
# real title defect, not merely a count bias; add proceeding words as new ones
# are seen in the wild.
_HEARING_TYPE_WORDS = frozenset(
    {
        "sentencing",
        "resentencing",
        "trial",
        "jury",
        "selection",
        "bench",
        "pretrial",
        "conference",
        "conf",
        "status",
        "scheduling",
        "initial",
        "appearance",
        "arraignment",
        "rearraignment",
        "detention",
        "bond",
        "bail",
        "hearing",
        "hearings",
        "motion",
        "motions",
        "change",
        "of",
        "plea",
        "oral",
        "argument",
        "telephonic",
        "evidentiary",
        "evid",
        "cipa",
        "fisa",
        "suppression",
        "suppress",
        "daubert",
        "franks",
        "markman",
        "final",
        "day",
        "probable",
        "cause",
        "show",
        "order",
        "review",
        "id",
        "preliminary",
        "injunction",
        "pi",
        "revocation",
        "competency",
        "settlement",
        "fairness",
        "in",
        "limine",
        "bill",
        "particulars",
        "mtd",
        "msj",
        "tro",
        "post",
        "pretrial",
        "charging",
        "excusal",
        "setting",
        "to",
        "standby",
        "trade",
        "secrets",
        "protective",
        "default",
        "judgment",
        "surrender",
        "extension",
        "superseding",
        "indictment",
        "waiver",
        "attorney",
        "appointment",
        "counsel",
        "briefing",
        "calendar",
        "call",
        "docket",
    }
)


def _hearing_key_name_tokens(key: Optional[str]) -> list[str]:
    """The non-vocabulary, non-numeric tokens of a hearing key — i.e. the
    defendant-name tokens. ``sentencing-lytvynenko`` → ``['lytvynenko']``;
    ``oral-argument`` → ``[]``; ``travis-initial-appearance-plea`` →
    ``['travis']``."""
    return [
        t
        for t in (key or "").split("-")
        if t and not t.isdigit() and t.lower() not in _HEARING_TYPE_WORDS
    ]


def _case_defendant_names(keys: Iterable[Optional[str]]) -> set[str]:
    """The set of distinct (lowercased) defendant-name tokens across a case's
    hearing keys. A case is treated as single-defendant when this set has at
    most one element."""
    names: set[str] = set()
    for k in keys:
        names.update(t.lower() for t in _hearing_key_name_tokens(k))
    return names


# Abbreviations / acronyms that hearing / deadline keys use, expanded to their
# full phrase so a fallback title reads "Status Conference" not "Status Conf",
# "Government response …" not "Govt response …", and "Motion for Summary
# Judgment" not "Msj". Only applied when humanizing an UNTITLED row's key — an
# explicit LLM title is never passed through here — so the only risk of a wrong
# expansion is a slightly-off fallback title, never a corrupted real one. Keep
# to unambiguous court-vocabulary abbreviations that actually appear in keys.
# The expansion VALUE is emitted verbatim (it is NOT re-title-cased), so it may
# be a multi-word phrase with lowercase connectives ("Motion for Summary
# Judgment"); spell each value exactly as it should render. This is what lets an
# acronym like "msj" expand cleanly — earlier this map was single-word-only
# because the humanizers blanket-``.title()``-cased the result, which would have
# turned "Motion for Summary Judgment" into "Motion For Summary Judgment";
# :func:`_humanize_key_tokens` now cases per token instead.
_KEY_ABBREVIATIONS = {
    "conf": "Conference",
    "govt": "Government",
    "msj": "Motion for Summary Judgment",
    "tro": "Temporary Restraining Order",
}
# NOTE on what does NOT belong here: an abbreviation that is also a plausible
# SURNAME must not be expanded. "pi" (preliminary injunction) was deliberately
# left out — "Pi" is a real surname, and because the deadline humanizer expands
# every token and the hearing humanizer already treats "pi" as proceeding
# vocabulary, a defendant named Pi would see an untitled "sentencing-pi" render
# as "Sentencing Preliminary Injunction" instead of their name. "msj" / "tro"
# are safe because they are not plausible surnames. Spell out preliminary
# injunction in the model prompt / an explicit title instead, never here.


def _humanize_key_tokens(tokens: list[str], *, expand: bool) -> str:
    """Join key tokens into a human title, casing PER TOKEN.

    A token that is a known abbreviation (and ``expand`` is True) becomes its
    full phrase from :data:`_KEY_ABBREVIATIONS`, emitted verbatim so a multi-word
    expansion keeps its own internal casing ("Motion for Summary Judgment", not
    "Motion For Summary Judgment"). Every other token is title-cased
    ("status" → "Status"). Per-token casing — rather than a blanket ``.title()``
    on the joined string — is what makes multi-word / lowercase-connective
    expansions render correctly. With ``expand=False`` no token is expanded, so
    the result is the plain humanization (used by :func:`_title_is_key_derived`
    to recognize rows stored before an abbreviation landed)."""
    out: list[str] = []
    for t in tokens:
        low = t.lower()
        if expand and low in _KEY_ABBREVIATIONS:
            out.append(_KEY_ABBREVIATIONS[low])
        else:
            out.append(t.title())
    return " ".join(out)


def _fallback_deadline_title(key: Optional[str], *, expand: bool = True) -> str:
    """Humanize a deadline key into a fallback title, expanding proceeding-type
    abbreviations (``govt`` → "Government", ``msj`` → "Motion for Summary
    Judgment") when ``expand`` is True.

    The deadline counterpart of :func:`_fallback_hearing_title`, but with NO
    defendant-name stripping — deadline keys are freeform ("govt-response-to-
    forfeiture-motion"), not "type + defendant", so a name heuristic would
    misfire. ``expand=False`` yields the plain humanization, so
    :func:`_title_is_key_derived` can still recognize a row stored before
    abbreviation expansion landed."""
    parts = [p for p in (key or "").split("-") if p]
    if not parts:
        return _key_to_title(key)
    return _humanize_key_tokens(parts, expand=expand)


def _fallback_hearing_title(
    key: Optional[str], defendant_names: set[str], *, expand: bool = True
) -> str:
    """Humanize a hearing key into a fallback title, applying the prompt's
    own naming rule deterministically: drop a redundant defendant name on a
    single-defendant docket, and render it as ``"<Type> - <Name>"`` on a
    multi-defendant one.

    ``defendant_names`` is the case-wide set from :func:`_case_defendant_names`.
    With no LLM title, ``sentencing-lytvynenko`` on a single-defendant case
    becomes "Sentencing"; on a multi-defendant case ``sentencing-vong``
    becomes "Sentencing - Vong". Falls back to the plain humanization when the
    key carries no proceeding-type words (nothing safe to keep).

    When ``expand`` is True (the default) proceeding-type abbreviations are
    expanded to the full phrase (``conf`` → "Conference"), so a key like
    ``status-conf-schmitz`` titles "Status Conference". ``expand=False`` yields
    the unexpanded form ("Status Conf"); it exists so :func:`_title_is_key_derived`
    can recognize a row stored before abbreviation expansion landed."""
    multi = len(defendant_names) > 1
    type_parts: list[str] = []
    name_parts: list[str] = []
    for part in (key or "").split("-"):
        if not part:
            continue
        if not part.isdigit() and part.lower() in defendant_names:
            name_parts.append(part)
        else:
            type_parts.append(part)
    if not type_parts:
        # Nothing but the name (and maybe a digit) — keep the plain form rather
        # than emit an empty title.
        return _key_to_title(key)
    type_title = _humanize_key_tokens(type_parts, expand=expand)
    if multi and name_parts:
        return f"{type_title} - {' '.join(name_parts).title()}"
    return type_title


def _title_is_key_derived(
    row: dict[str, Any],
    key_field: str = "hearing_key",
    defendant_names: Optional[set[str]] = None,
) -> bool:
    """True when the row's title is one our fallback humanizer would produce —
    i.e. the LLM supplied no explicit title, so the title carries nothing the
    key doesn't.

    ``key_field`` selects the row's key column so the check works for deadlines
    (``deadline_key``) as well as hearings (``hearing_key``). Always recognizes
    the plain :func:`_key_to_title` humanization that the oldest rows stored.
    For a ``deadline_key`` it ALSO recognizes the :func:`_fallback_deadline_title`
    forms (with and without abbreviation expansion). For a hearing, when
    ``defendant_names`` is given, it recognizes the name-aware
    :func:`_fallback_hearing_title` forms (with and without expansion) too — so a
    row written by an earlier version of the fallback ("Status Conf", "Govt
    Response …") is still seen as key-derived and can be recomputed to the
    canonical form ("Status Conference", "Government Response …"). An explicit
    LLM title matches none of these and is left alone.

    Recognition is EXACT-match only — never a looser word-set or
    case-insensitive comparison. An explicit LLM title routinely shares the
    key's words while differing in punctuation, casing, or order that carries
    meaning ("Telephonic Pretrial Conference (CIPA)" vs the humanized
    "Telephonic Pretrial Conference Cipa"; "Motion in Limine Hearing" vs
    "Motion Hearing In Limine"; "Order to Show Cause Hearing" vs "Order To Show
    Cause Hearing"), so any fuzzy match would mis-classify those as key-derived
    and the heal would overwrite real titles with the inferior humanization."""
    title = row.get("title") or ""
    key = row.get(key_field)
    if title == _key_to_title(key):
        return True
    if key_field == "deadline_key":
        return title in (
            _fallback_deadline_title(key, expand=True),
            _fallback_deadline_title(key, expand=False),
        )
    if defendant_names is None:
        return False
    return title in (
        _fallback_hearing_title(key, defendant_names, expand=True),
        _fallback_hearing_title(key, defendant_names, expand=False),
    )


def _best_dedupe_title(
    target: dict[str, Any],
    cluster: list[dict[str, Any]],
    key_field: str = "hearing_key",
) -> Optional[str]:
    """Choose a clean title for a dedupe survivor, or None to leave it alone.

    A drift survivor's title is usually key-derived (the LLM rarely titles
    these), so off a ``-2`` key it reads "Sentencing Lytvynenko 2". When the
    survivor's own title is explicit, keep it (None). Otherwise prefer an
    absorbed sibling's explicit (non-key-derived) title — the same reasoning as
    :func:`_best_proceeding_notes`. When every cluster title is key-derived,
    return None: choosing the suffix-free base as the survivor already yields a
    clean key-derived title, and a surviving ``-N`` whose suffix is meaningful
    must NOT be stripped.

    ``key_field`` selects the key column so the helper serves deadlines too.
    """
    if not _title_is_key_derived(target, key_field):
        return None
    target_key = target.get(key_field)
    explicit = [
        h
        for h in cluster
        if h.get(key_field) != target_key and not _title_is_key_derived(h, key_field)
    ]
    if not explicit:
        return None
    best = min(
        explicit,
        key=lambda h: (-len(h.get("title") or ""), h.get(key_field) or ""),
    )
    return best.get("title")


# Trailing clerk / court-staff metadata PACER appends to a docket entry's text
# — "(afm, COURT STAFF)", "(Date Filed: 3/24/2026)", "(Entered: 03/24/2026)",
# "(This is a text-only entry ... There is no document associated ...)". Useful
# to nobody reading a calendar, so we strip it when promoting a record entry's
# own text into a hearing's notes.
_DOCKET_TEXT_TRAILER_RE = re.compile(
    r"\s*\((?:[^()]*\b(?:COURT STAFF|Date Filed|Entered|text-only entry|"
    r"no document associated)\b[^()]*)\)\s*$",
    re.IGNORECASE,
)


def _proceeding_notes_from_entry(entry: dict[str, Any]) -> Optional[str]:
    """The record entry's own text, lightly trimmed, for use as hearing notes.

    The docket text of a minute entry / transcript / clerk's notes IS the
    account of the proceeding. This is the fallback the MARK_HELD supersede
    rule and the heal sweep use when no cleaner LLM-written notes are available
    — the LLM routinely omits ``notes`` on a MARK_HELD action for an
    already-held row. Only the trailing clerk/court-staff metadata
    parentheticals are stripped; the substantive text is left verbatim.
    """
    text = (entry.get("description") or entry.get("short_description") or "").strip()
    # Strip the trailing metadata groups one at a time (there are usually
    # several stacked: the text-only note, the staff initials, Date Filed,
    # Entered).
    while True:
        stripped = _DOCKET_TEXT_TRAILER_RE.sub("", text).rstrip()
        if stripped == text:
            break
        text = stripped
    return text or None


_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _hearing_date_tokens(hearing: dict[str, Any]) -> list[str]:
    """Court-local date of a hearing, rendered the ways a docket entry writes it.

    A minute entry for a held proceeding restates the date ("...held on
    3/24/2026"), so the heal sweep uses these tokens to confirm a candidate
    record actually describes THIS hearing rather than a sibling proceeding
    that merely shares the row's source list (a sentencing row must not adopt a
    status-conference record). Returns numeric (padded / unpadded, 4- and
    2-digit year) and spelled-month forms; empty when the hearing has no start.
    """
    starts = hearing.get("starts_at_utc")
    if not starts:
        return []
    try:
        dt = datetime.fromisoformat(starts)
    except (ValueError, TypeError):
        return []
    tzname = hearing.get("timezone")
    if tzname:
        try:
            dt = dt.astimezone(ZoneInfo(tzname))
        except (ZoneInfoNotFoundError, ValueError):
            pass  # fall back to the UTC date when the tz is unrecognized
    d = dt.date()
    m, day, y, yy = d.month, d.day, d.year, d.year % 100
    return [
        f"{m}/{day}/{y}",
        f"{m:02d}/{day:02d}/{y}",
        f"{m}/{day}/{yy:02d}",
        f"{m:02d}/{day:02d}/{yy:02d}",
        f"{_MONTH_NAMES[m - 1]} {day}, {y}",
    ]


# Proceeding-type vocabulary: each canonical tag plus the pattern that signals
# it in a lowercased, hyphen-normalized blob. The heal sweep reduces both the
# hearing (key + title) and a candidate record to type tags and requires them
# to overlap, so a "sentencing" row can't adopt a "status conference" record
# that merely fell on the same date (date-matching alone can't tell them
# apart). An untyped row imposes no type constraint.
_PROCEEDING_TYPE_SIGNALS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("sentencing", re.compile(r"sentenc")),
    ("status conference", re.compile(r"status conf")),
    ("initial appearance", re.compile(r"initial appearance")),
    ("arraignment", re.compile(r"arraign")),
    ("plea", re.compile(r"\bplea")),
    ("pretrial", re.compile(r"pre ?trial")),
    ("trial", re.compile(r"\btrial")),
    ("motion", re.compile(r"motion|in limine|daubert|suppress")),
    ("show cause", re.compile(r"show cause|\bosc\b")),
    ("charging conference", re.compile(r"charging conf")),
    ("oral argument", re.compile(r"oral arg")),
    ("evidentiary", re.compile(r"evidentiary")),
    ("detention", re.compile(r"detention")),
)


def _proceeding_types(text: Optional[str]) -> set[str]:
    """The proceeding-type tags a hearing key/title or a record text signals.

    Used by the heal sweep to require a candidate record to describe the SAME
    KIND of proceeding the row is keyed for. An untyped row (no recognizable
    type) returns an empty set, imposing no constraint.
    """
    if not text:
        return set()
    blob = text.lower().replace("-", " ")
    tags = {tag for tag, rx in _PROCEEDING_TYPE_SIGNALS if rx.search(blob)}
    if "trial" in tags and "pretrial" in tags:
        # "pretrial" contains "trial"; keep the bare "trial" tag only if a
        # standalone "trial" survives removing the pretrial phrase.
        if not re.search(r"\btrial", re.sub(r"pre ?trial\w*", " ", blob)):
            tags.discard("trial")
    return tags


# The proceeding a minute entry RECORDS is named at its head — the phrase right
# after "...before Judge <name>:" (the dominant format) or right after
# "MINUTES OF" — and ends at "as to <party>" / "held" / "before" / a period or
# colon. Matching the proceeding type against ONLY this name (not the whole
# text) separates "recorded a status conference" from a status conference whose
# body says "...Sentencing set for <date>"; the latter mention is in the body,
# never the name. (The sentencing-ding class: a sentencing row whose only
# same-date source is the status-conference minute entry that SET the
# sentencing date — that record names "Status Conference", so a
# sentencing-typed row correctly declines it.)
_PROCEEDING_NAME_RE = re.compile(
    r"minutes?\s+of\s+(?P<a>.+?)(?:\s+(?:as to|held|before)\b|[.:]|$)"
    r"|:\s*(?P<b>.+?)(?:\s+(?:as to|held|before)\b|[.:]|$)",
    re.IGNORECASE,
)


def _record_proceeding_name(text: str) -> str:
    """The proceeding a record NAMES (for type matching), or the full text.

    Returns just the named proceeding ("Status Conference", "Change of Plea
    Hearing") so a body mention of a different, future proceeding can't
    masquerade as the record's own type. Falls back to the whole text for the
    rare record that fits neither preamble.
    """
    m = _PROCEEDING_NAME_RE.search(text)
    if not m:
        return text
    return m.group("a") or m.group("b") or text


def heal_proceeding_notes(store: Store, *, apply: bool = False) -> list[dict[str, Any]]:
    """Retroactively fix hearing notes that regressed to a setup notice.

    Deterministic, no LLM. For every hearing whose notes are empty or a
    pre-hearing administrative notice (clerk's notice of Zoom access /
    courtroom change / scheduling) but whose source entries include the RECORD
    of the proceeding (minute entry / transcript / clerk's notes of proceedings
    held), replace the notes with that record's own text — the same preference
    the MARK_HELD supersede and dedupe-aware notes-selection rules apply at
    sync time, here applied to rows already collapsed in the store (the
    sibling that held the good notes may already have been deleted by a dedupe
    merge, so re-running sync can't recover them).

    Two safeguards keep the blind source-list scan from attaching the WRONG
    proceeding's record (a row's ``source_entry_ids`` legitimately pools
    related proceedings — the status conference that scheduled a hearing is one
    of its sources): the chosen record must (1) restate the row's own date
    (``_hearing_date_tokens``) and (2) describe the same KIND of proceeding the
    row is keyed for (``_proceeding_types``). A row no source record both
    corroborates by date AND matches by type is left alone rather than guessed.

    Hearings whose notes already describe the proceeding, and hearings that
    carry a non-empty NON-administrative note (a deliberately curated
    scheduling note that isn't the regression), are left untouched. Returns one
    dict per changed row — ``case_id`` / ``hearing_key`` / ``old`` / ``new`` —
    so a dry run can report what it would do. When ``apply`` is True the
    changes are written and committed.
    """
    rows = store.conn.execute("SELECT * FROM hearings").fetchall()
    changes: list[dict[str, Any]] = []
    for row in rows:
        h = Store._row_to_hearing(row)
        notes = h.get("notes")
        # Already describes the proceeding, or carries a curated non-setup note
        # — neither is the regression class, so leave it alone.
        if _describes_proceeding(notes):
            continue
        if notes and notes.strip() and not _is_admin_notice(notes):
            continue
        sids = h.get("source_entry_ids") or []
        if not sids:
            continue
        # Look the source entries up by id directly — a hearing's sources can
        # live on sibling dockets, so don't constrain by docket_id.
        placeholders = ",".join("?" * len(sids))
        entry_rows = store.conn.execute(
            f"SELECT entry_id, description, short_description FROM entries "
            f"WHERE entry_id IN ({placeholders})",
            [int(s) for s in sids],
        ).fetchall()
        # A record only heals this row if it CORROBORATES the row's own date —
        # the minute entry restates "...held on <date>". Without this, a row
        # could adopt a sibling proceeding's record that merely shares its
        # source list (a sentencing row picking up the status-conference minute
        # entry that scheduled it). A row whose date no source record restates
        # is left alone rather than guessed.
        date_tokens = _hearing_date_tokens(h)
        hearing_types = _proceeding_types(
            f"{h.get('hearing_key') or ''} {h.get('title') or ''}"
        )
        candidates: list[str] = []
        for er in entry_rows:
            ed = dict(er)
            if not _entry_records_proceeding(ed):
                continue
            text = _proceeding_notes_from_entry(ed)
            if not text:
                continue
            if date_tokens and not any(tok in text for tok in date_tokens):
                continue
            # The record must describe the SAME KIND of proceeding the row is
            # keyed for — a sentencing row must not adopt a status-conference
            # record that happens to share its date + source list. Match the
            # type against the proceeding the record NAMES, not its body (which
            # may schedule a different, future proceeding).
            if hearing_types and not (
                hearing_types & _proceeding_types(_record_proceeding_name(text))
            ):
                continue
            candidates.append(text)
        if not candidates:
            continue
        # Prefer a substantive record (minute entry / clerk's notes) over a
        # transcript filing, then the richest text. `best` is always a
        # non-empty record text and `notes` is empty or an administrative
        # notice here (the gates above), so it can never equal `notes` — no
        # same-value guard needed.
        best = min(candidates, key=lambda t: (_proceeding_record_rank(t), -len(t)))
        changes.append(
            {
                "case_id": h.get("case_id"),
                "hearing_key": h.get("hearing_key"),
                "old": notes,
                "new": best,
            }
        )
        if apply:
            merged = dict(h)
            merged["notes"] = best
            store.upsert_hearing(merged)
    if apply and changes:
        store.conn.commit()
    return changes


# An end-of-sync dedupe sweep records which sibling keys it absorbed onto the
# survivor's audit_notes, e.g. "Absorbed sibling key(s) sentencing-lytvynenko:
# <reason>" or "...key(s) detention-hearing-lytvynenko at same UTC slot <ts>".
# The heal sweep reads it back to recover the suffix-free base of an
# already-collapsed survivor (the base row was deleted at merge time).
_ABSORBED_RE = re.compile(
    r"Absorbed sibling key\(s\)\s+(?P<keys>.+?)(?::| at same UTC slot|\n|$)"
)


def _absorbed_sibling_keys(audit_notes: Optional[str]) -> set[str]:
    """The hearing keys a dedupe sweep recorded as absorbed onto this row."""
    out: set[str] = set()
    for m in _ABSORBED_RE.finditer(audit_notes or ""):
        for k in m.group("keys").split(","):
            k = k.strip()
            if k:
                out.add(k)
    return out


def heal_drifted_keys(store: Store, *, apply: bool = False) -> list[dict[str, Any]]:
    """Retroactively canonicalize hearing keys left as ``base-<digits>`` drift.

    Deterministic, no LLM, no CourtListener. The end-of-sync dedupe sweeps
    collapse cross-record / vocabulary key drift, but historically kept the
    ``-N`` row as the survivor (it carried more source_entry_ids), leaving the
    drift suffix in the key — which the key-derived title fallback then renders
    to subscribers as "Sentencing Lytvynenko 2". Re-running sync can't fix an
    already-collapsed survivor (its suffix-free sibling was deleted, so there's
    no cluster to re-merge). This sweep repairs them by two PROVABLE-drift
    signals; anything else is left alone, so a MEANINGFUL trailing number
    (sequential status conferences, trial days) is never touched.

    Signal 1 — absorption audit (the user-visible case): the row's
    ``audit_notes`` records it absorbed its own suffix-free base, and that base
    is no longer a row (the merge deleted it). RENAME ``base-N`` → ``base``,
    clearing the gcal/m365 ids so the next emit re-creates cleanly, and
    recomputing a key-derived title from the canonical key.

    Signal 2 — same-slot coexistence (store hygiene, usually cancelled rows the
    sweeps don't cover): the suffix-free ``base`` still exists in the same
    logical PACER group at the same ``starts_at_utc``. DELETE ``base-N`` after
    folding its source_entry_ids onto ``base`` — the same merge the dedupe
    sweeps do, extended to statuses they skip.

    Returns one dict per changed row (``case_id`` / ``hearing_key`` /
    ``action`` / ``new_key`` / ``old_title`` / ``new_title``) so a dry run can
    report what it would do. When ``apply`` is True the changes are written and
    committed in a single transaction.
    """
    rows = store.conn.execute("SELECT * FROM hearings").fetchall()
    changes: list[dict[str, Any]] = []
    for row in rows:
        h = Store._row_to_hearing(row)
        key = h.get("hearing_key") or ""
        base = _drift_base(key)
        if not base:
            continue
        case_id = h["case_id"]
        base_row = store.get_hearing(case_id, base)
        absorbed = _absorbed_sibling_keys(h.get("audit_notes"))

        if base_row is None and base in absorbed:
            # Signal 1: rename base-N -> base (base is provably free).
            if _title_is_key_derived(h):
                names = _case_defendant_names(
                    [r.get("hearing_key") for r in store.get_hearings(case_id)] + [base]
                )
                new_title = _fallback_hearing_title(base, names)
            else:
                new_title = h.get("title")
            changes.append(
                {
                    "case_id": case_id,
                    "hearing_key": key,
                    "action": "rename",
                    "new_key": base,
                    "old_title": h.get("title"),
                    "new_title": new_title,
                }
            )
            if apply:
                new_row = dict(h)
                new_row["hearing_key"] = base
                new_row["title"] = new_title
                # Fresh key: re-derive the gcal id from it and force a clean
                # M365 re-create. gcal_event_id is re-derived at emit;
                # m365_event_id is not written by upsert_hearing, so the new
                # row starts NULL (the old key's Graph event orphans — the
                # one-time cost of a rename).
                new_row["gcal_event_id"] = None
                store.conn.execute(
                    "DELETE FROM hearings WHERE case_id=? AND hearing_key=?",
                    (case_id, key),
                )
                store.upsert_hearing(new_row)
        elif base_row is not None and _same_logical_slot(store, h, base_row):
            # Signal 2: base coexists at the same slot -> fold sources into
            # base and delete the -N row (mirrors the dedupe merge).
            merged_sources: list[Any] = list(base_row.get("source_entry_ids") or [])
            seen: set[Any] = set(merged_sources)
            for sid in h.get("source_entry_ids") or []:
                if sid not in seen:
                    seen.add(sid)
                    merged_sources.append(sid)
            changes.append(
                {
                    "case_id": case_id,
                    "hearing_key": key,
                    "action": "delete",
                    "new_key": base,
                    "old_title": h.get("title"),
                    "new_title": base_row.get("title"),
                }
            )
            if apply:
                base_row["source_entry_ids"] = merged_sources
                better_notes = _best_proceeding_notes(base_row, [base_row, h])
                if better_notes is not None:
                    base_row["notes"] = better_notes
                better_title = _best_dedupe_title(base_row, [base_row, h])
                if better_title is not None:
                    base_row["title"] = better_title
                base_row["audit_notes"] = _append_audit_line(
                    base_row.get("audit_notes"),
                    "heal-drift",
                    f"Absorbed drift sibling key {key} at same UTC slot "
                    f"{base_row.get('starts_at_utc')}",
                )
                store.upsert_hearing(base_row)
                store.conn.execute(
                    "DELETE FROM hearings WHERE case_id=? AND hearing_key=?",
                    (case_id, key),
                )
    if apply and changes:
        store.conn.commit()
    return changes


def heal_key_derived_titles(
    store: Store, *, apply: bool = False
) -> list[dict[str, Any]]:
    """Recompute key-derived titles so a hearing drops its redundant
    single-defendant name and both hearings AND deadlines expand proceeding-type
    abbreviations.

    Deterministic, no LLM, no CourtListener. A row the LLM never titled falls
    back to the humanized key: a hearing carries the defendant slug the key
    holds for disambiguation (``sentencing-lytvynenko`` → "Sentencing
    Lytvynenko" instead of the clean "Sentencing"), and either kind can carry a
    key abbreviation (``status-conf-schmitz`` → "Status Conf"; ``govt-status-
    report`` → "Govt Status Report"). The write-time fallbacks now apply the
    name rule (:func:`_fallback_hearing_title`) and abbreviation expansion
    (also :func:`_fallback_deadline_title`), but rows stored before that landed
    keep the old title; this sweep repairs them.

    Touches ONLY rows whose CURRENT title is a fallback-derived form
    (:func:`_title_is_key_derived`), so an explicit LLM title is never
    rewritten. Each hearing case's defendant set is read from that case's
    hearing keys, so a genuine co-defendant docket keeps its names; deadlines
    get abbreviation expansion only (freeform keys, no name stripping). Returns
    one dict per changed row (``table`` / ``key`` / ``case_id`` / ``old_title`` /
    ``new_title``); ``apply`` writes and commits the changes.
    """
    changes: list[dict[str, Any]] = []

    hearing_rows = [
        Store._row_to_hearing(r)
        for r in store.conn.execute("SELECT * FROM hearings").fetchall()
    ]
    by_case: dict[str, list[dict[str, Any]]] = {}
    for h in hearing_rows:
        by_case.setdefault(h["case_id"], []).append(h)
    for case_id, case_rows in by_case.items():
        names = _case_defendant_names([h.get("hearing_key") for h in case_rows])
        for h in case_rows:
            if not _title_is_key_derived(h, "hearing_key", names):
                continue
            key = h.get("hearing_key") or ""
            new_title = _fallback_hearing_title(key, names)
            if new_title == (h.get("title") or ""):
                continue
            changes.append(
                {
                    "table": "hearings",
                    "key": key,
                    "case_id": case_id,
                    "old_title": h.get("title"),
                    "new_title": new_title,
                }
            )
            if apply:
                updated = dict(h)
                updated["title"] = new_title
                store.upsert_hearing(updated)

    deadline_rows = [
        Store._row_to_deadline(r)
        for r in store.conn.execute("SELECT * FROM deadlines").fetchall()
    ]
    for d in deadline_rows:
        if not _title_is_key_derived(d, "deadline_key"):
            continue
        key = d.get("deadline_key") or ""
        new_title = _fallback_deadline_title(key)
        if new_title == (d.get("title") or ""):
            continue
        changes.append(
            {
                "table": "deadlines",
                "key": key,
                "case_id": d["case_id"],
                "old_title": d.get("title"),
                "new_title": new_title,
            }
        )
        if apply:
            updated = dict(d)
            updated["title"] = new_title
            store.upsert_deadline(updated)

    if apply and changes:
        store.conn.commit()
    return changes


def heal_drifted_deadline_keys(
    store: Store, *, apply: bool = False
) -> list[dict[str, Any]]:
    """The deadline analogue of :func:`heal_drifted_keys`.

    The same cross-record key drift that gives hearings a "Sentencing
    Lytvynenko 2" row also hits deadlines: when CourtListener splits one
    logical PACER docket into several records (bug #7345), the extractor
    processing the second record mints ``transcript-release-lytvynenko-12-17-2``
    for a deadline the first record already has as
    ``transcript-release-lytvynenko-12-17``. The 0.18.0 extractor fix prevents
    NEW drift, but pre-fix rows remain, and deadlines have no end-of-sync
    dedupe sweep to collapse them.

    This is NOT the forbidden deterministic same-slot deadline merge (see the
    "Deadlines deliberately have NO same-slot dedupe sweep" design note): it
    collapses ONLY a literal ``base`` / ``base-<digits>`` drift pair that
    coexists in the SAME logical PACER group at the SAME ``due_at_utc``. Two
    genuinely distinct deadlines that merely share a date have descriptive,
    different keys (not a base/base-N pairing), so they are never touched —
    the us-v-ding distinct-transcript clusters are safe.

    Returns one dict per changed row; ``apply`` writes and commits.
    """
    rows = store.conn.execute("SELECT * FROM deadlines").fetchall()
    changes: list[dict[str, Any]] = []
    for row in rows:
        d = Store._row_to_deadline(row)
        key = d.get("deadline_key") or ""
        base = _drift_base(key)
        if not base:
            continue
        case_id = d["case_id"]
        base_row = store.get_deadline(case_id, base)
        absorbed = _absorbed_sibling_keys(d.get("audit_notes"))

        if base_row is None and base in absorbed:
            # Signal 1: rename base-N -> base (base is provably free). Deadline
            # keys are freeform, so the title falls back to the plain
            # humanization — no defendant-name stripping.
            new_title = (
                _key_to_title(base)
                if _title_is_key_derived(d, "deadline_key")
                else d.get("title")
            )
            changes.append(
                {
                    "case_id": case_id,
                    "deadline_key": key,
                    "action": "rename",
                    "new_key": base,
                    "old_title": d.get("title"),
                    "new_title": new_title,
                }
            )
            if apply:
                new_row = dict(d)
                new_row["deadline_key"] = base
                new_row["title"] = new_title
                new_row["gcal_event_id"] = None
                store.conn.execute(
                    "DELETE FROM deadlines WHERE case_id=? AND deadline_key=?",
                    (case_id, key),
                )
                store.upsert_deadline(new_row)
        elif base_row is not None and _same_logical_slot(
            store, d, base_row, slot_field="due_at_utc"
        ):
            # Signal 2: base coexists at the same slot -> fold sources into
            # base and delete the -N row.
            merged_sources: list[Any] = list(base_row.get("source_entry_ids") or [])
            seen: set[Any] = set(merged_sources)
            for sid in d.get("source_entry_ids") or []:
                if sid not in seen:
                    seen.add(sid)
                    merged_sources.append(sid)
            better_title = _best_dedupe_title(base_row, [base_row, d], "deadline_key")
            changes.append(
                {
                    "case_id": case_id,
                    "deadline_key": key,
                    "action": "delete",
                    "new_key": base,
                    "old_title": d.get("title"),
                    "new_title": better_title
                    if better_title is not None
                    else base_row.get("title"),
                }
            )
            if apply:
                base_row["source_entry_ids"] = merged_sources
                if better_title is not None:
                    base_row["title"] = better_title
                base_row["audit_notes"] = _append_audit_line(
                    base_row.get("audit_notes"),
                    "heal-drift",
                    f"Absorbed drift sibling key {key} at same due slot "
                    f"{base_row.get('due_at_utc')}",
                )
                store.upsert_deadline(base_row)
                store.conn.execute(
                    "DELETE FROM deadlines WHERE case_id=? AND deadline_key=?",
                    (case_id, key),
                )
    if apply and changes:
        store.conn.commit()
    return changes


def _same_logical_slot(
    store: Store,
    a: dict[str, Any],
    b: dict[str, Any],
    slot_field: str = "starts_at_utc",
) -> bool:
    """True when two rows share a slot time AND the same logical PACER docket
    group (same docket_number + court_id), so a base/base-N pair across them is
    unambiguous key drift rather than two distinct proceedings.

    ``slot_field`` is ``starts_at_utc`` for hearings and ``due_at_utc`` for
    deadlines."""
    if a.get(slot_field) != b.get(slot_field) or not a.get(slot_field):
        return False
    did_a, did_b = a.get("docket_id"), b.get("docket_id")
    if did_a == did_b:
        return True
    if did_a is None or did_b is None:
        return False
    ma = store.get_docket_meta(did_a) or {}
    mb = store.get_docket_meta(did_b) or {}
    return (
        ma.get("docket_number") is not None
        and ma.get("docket_number") == mb.get("docket_number")
        and ma.get("court_id") == mb.get("court_id")
    )


def _default_duration(hearing_type: str | None, time_set: bool) -> int:
    if not time_set:
        return 0  # all-day
    return {
        "sentencing": 90,
        "trial": 240,
        "oral_argument": 60,
        "evidentiary_hearing": 120,
        "motion_hearing": 60,
        "plea_hearing": 45,
        "change_of_plea": 45,
        "arraignment": 30,
        "initial_appearance": 30,
        "status_conference": 30,
        "telephonic_conference": 30,
    }.get(hearing_type or "", 60)


class CaseSyncer:
    def __init__(self, cl: CourtListener, store: Store):
        self.cl = cl
        self.store = store

    # --- shared helpers (used by polling sync_case AND the webhook server) ---

    def _hearing_fallback_title(self, case_id: str, key: str) -> str:
        """Fallback title for a hearing the LLM left untitled.

        Applies the prompt's "append the defendant ONLY when multi-defendant"
        rule deterministically (see :func:`_fallback_hearing_title`), so a
        single-defendant docket gets "Sentencing" rather than the redundant
        "Sentencing Lytvynenko". The case's defendant set is read from the
        already-stored hearings plus the new key."""
        keys = [h.get("hearing_key") for h in self.store.get_hearings(case_id)]
        keys.append(key)
        return _fallback_hearing_title(key, _case_defendant_names(keys))

    def _is_cross_court_mutation(
        self,
        existing: Optional[dict[str, Any]],
        current_docket_id: int,
    ) -> Optional[tuple[Optional[str], Optional[str]]]:
        """Detect when an action would mutate a row owned by another court.

        The per-entry LLM context filter (``get_hearings_in_court`` /
        ``get_deadlines_in_court``) prevents the LLM from *seeing* sibling-
        court rows on the same case, but the action-apply layer looks up
        ``existing`` by ``(case_id, key)`` only — so when the LLM in court
        B independently invents a kebab-case key that collides with an
        existing court-A row (a generic slug like
        ``petitioner-reply-brief-appellate`` is hit-prone), the court-B
        entry pollutes the court-A row's ``source_entry_ids`` and can
        clobber its fields. This guard reproduces the same-court
        principle at the apply step.

        Returns ``(existing_court, current_court)`` when both can be
        resolved and they differ; ``None`` otherwise (no existing row,
        same docket, or either side's court metadata isn't cached — fall
        through and behave as before).
        """
        if not existing:
            return None
        existing_docket = existing.get("docket_id")
        if not existing_docket or existing_docket == current_docket_id:
            return None
        existing_court = (self.store.get_docket_meta(existing_docket) or {}).get(
            "court_id"
        )
        current_court = (self.store.get_docket_meta(current_docket_id) or {}).get(
            "court_id"
        )
        if not existing_court or not current_court:
            return None
        if existing_court == current_court:
            return None
        return (existing_court, current_court)

    def ensure_docket_cached(self, docket_id: int) -> dict[str, Any]:
        """Return cached docket meta, fetching from CourtListener exactly once if missing.

        Webhook payloads don't include parent-docket metadata, so the first
        time we see a docket via webhook we have to do one /dockets/ GET to
        learn its court_id (and therefore its timezone). After that everything
        is cached and incoming webhooks make zero CourtListener calls.
        """
        meta = self.store.get_docket_meta(docket_id)
        if meta and meta.get("court_id"):
            return meta
        docket = self.cl.get_docket(docket_id)
        self.store.upsert_docket_meta(
            docket_id,
            {
                "court_id": docket.get("court_id"),
                "docket_number": docket.get("docket_number"),
                "case_name": docket.get("case_name"),
                "absolute_url": docket.get("absolute_url"),
                "date_last_filing": docket.get("date_last_filing"),
            },
        )
        self._ensure_court(docket.get("court_id") or "")
        return self.store.get_docket_meta(docket_id) or {}

    def process_entry(
        self,
        case: CaseConfig,
        docket_id: int,
        entry: dict[str, Any],
        *,
        stats: Optional[dict[str, int]] = None,
    ) -> bool:
        """End-to-end processing for one entry: filter, LLM extract, store.

        Used by both polling ``sync_case`` and the webhook receiver, so the
        two paths produce identical hearing rows.
        """
        if stats is None:
            stats = {"entries_seen": 0, "entries_processed": 0, "actions": 0}

        eid = entry["id"]
        fp = fingerprint_entry(entry)
        if self.store.entry_seen(docket_id, eid, fp):
            return False

        meta = self.ensure_docket_cached(docket_id)
        court_id = meta.get("court_id") or ""
        tz = tz_for(court_id)

        processed = self._handle_entry(case, docket_id, court_id, tz, entry, stats)
        # Persist the full description body when the entry is either:
        #   (a) hearing/deadline-relevant — already LLM-processed, body is
        #       needed for `get_recent_relevant_entries` cross-entry context
        #       and emit-time description rendering; or
        #   (b) primary-document or disposition — needed so the summary
        #       pipeline can find these entries locally instead of
        #       re-fetching the same docket-entries pages from CourtListener right
        #       after sync wrote them down.
        # Everything else (notices, briefs, attorney appearances, etc.) gets
        # a fingerprint-only stub: dedup keeps working, but no dead-weight
        # body text.
        summary_relevant = summary_mod.is_summary_relevant(entry)
        store_full = processed or summary_relevant
        self.store.mark_entry(
            docket_id,
            eid,
            entry.get("date_modified") or "",
            fp,
            date_filed=entry.get("date_filed"),
            entry_number=entry.get("entry_number"),
            description=entry.get("description") if store_full else None,
            short_description=entry.get("short_description") if store_full else None,
            recap_documents=compact_recap_documents(entry) if store_full else None,
        )
        # Advance the docket's date_modified to this entry's value if newer.
        # date_modified is the docket-level short-circuit cutoff — the
        # polling path sets it from the parent docket at end-of-loop, but
        # the webhook path never sees the parent docket per delivery, so
        # without this conditional bump webhook-only deployments would
        # never short-circuit unchanged dockets on subsequent polls.
        entry_dm = entry.get("date_modified") or ""
        if entry_dm:
            self.store.bump_docket_last_modified(docket_id, entry_dm)
        # Same idea for the index page's "Last filing" date: webhook
        # deliveries don't refetch the parent docket, so CourtListener's
        # ``date_last_filing`` would lag the entry we just processed.
        # Use the entry's own ``date_filed`` as a forward-only stand-in;
        # the next docket fetch overwrites it with CourtListener's authoritative
        # value via ``upsert_docket_meta``.
        entry_df = entry.get("date_filed") or ""
        if entry_df:
            self.store.bump_docket_last_filing(docket_id, entry_df)
        # Flag the case_summaries row stale when this entry looks like a
        # primary document (superseding indictment, amended complaint,
        # etc.) or a disposition (judgment, plea agreement, verdict,
        # dismissal, dispositive memo). These are exactly the entries that
        # change the substantive answer to "what is this case about, and
        # where does it stand?" — so the next sync/webhook auto-emit will
        # regenerate the summary before re-rendering the index. We check
        # this independently of `processed` because primary documents
        # and judgments rarely match the hearing-relevance regex but are
        # the most important signals for the summary. The stale flag
        # targets the LOGICAL PACER docket (docket_number, court_id)
        # rather than the CourtListener docket_id — CourtListener can split one
        # PACER docket across multiple docket_id rows (see the docket
        # grouping design decision in AGENTS.md), and we want the next
        # refresh to regenerate the single pooled summary, not three
        # near-duplicates.
        if summary_relevant:
            meta = self.store.get_docket_meta(docket_id) or {}
            docket_number = meta.get("docket_number")
            court_id = meta.get("court_id")
            if docket_number and court_id:
                self.store.mark_summary_stale(case.case_id, docket_number, court_id)
        return processed

    # --- placeholder reconcile (enrichment of webhook-delivered stubs) ---

    def reconcile_placeholders(
        self,
        case: CaseConfig,
        *,
        filed_after: str,
        document_filed_after: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, int]:
        """Re-check this case's placeholder entries for upstream enrichment.

        A docket-alert webhook delivers an entry once, at creation — often
        as a stub whose document text isn't available yet (see
        :func:`is_pending_enrichment`). CourtListener later fills in the
        description / makes the PDF available but does NOT fire a second
        webhook (only an updated email alert — CourtListener issue #7423),
        so the webhook path never re-delivers the enriched entry, and the
        per-docket polling short-circuit can take until the next full sync
        to notice. This sweep closes that gap cheaply: for each
        still-pending placeholder on the case's dockets filed on/after
        ``filed_after``, it re-fetches the entry BY ID (one request) and
        re-runs ``process_entry``. If the entry enriched, its fingerprint
        flips and the normal pipeline reschedules / updates from it (and
        flips the summary stale via the upsert chokepoint); if not, the
        fingerprint matches and it's a no-op.

        Cost is one CourtListener request per pending placeholder that is due —
        O(pending placeholders), independent of the docket count — so it
        scales with filing activity like the webhook path, not with the
        size of the caseload like a full per-docket poll. ``filed_after``
        (an ISO date the caller derives from an age cutoff) bounds the
        retries so a stub that never enriches drops out of scope rather
        than being re-checked forever. Within that window,
        :func:`is_recheck_due` spaces the re-checks out (doubling interval,
        measured from the entry's ``date_modified``), so a stub that never
        fills in costs a handful of requests rather than one per run.

        When ``document_filed_after`` is given, the sweep also re-checks
        pending document entries (see :func:`is_pending_document`): entries
        the summary reads whose docket text is filled in but whose PDF isn't
        on RECAP yet. A purchase can come weeks after filing, so these get
        their own, longer window — and :func:`is_recheck_due` spaces the
        re-checks out (doubling interval) so an entry whose PDF is never
        bought costs a handful of requests, not one per run. A newly
        available document flips the fingerprint, and ``process_entry``
        marks the summary stale, so the caller's stale-summary refresh
        regenerates it with the document's text and link.
        """
        stats: dict[str, int] = {
            "checked": 0,
            "entries_processed": 0,
            "actions": 0,
        }
        current = now or datetime.now(timezone.utc)
        rows = self.store.get_empty_body_entries_since(
            case.dockets, filed_after=filed_after
        )
        for row in rows:
            # The store query guarantees a non-null recap_documents JSON and
            # an empty description; apply the doc-level half of the predicate
            # here (the SQL can't reach into the JSON), so a row whose docs
            # are all available/sealed is skipped without a fetch.
            docs = json.loads(row["recap_documents"])
            if not is_pending_enrichment({"description": "", "recap_documents": docs}):
                continue
            # Back off from when CourtListener last changed the entry, so a
            # fresh stub is still re-checked within about an hour but one
            # that never fills in stops costing a request every run.
            started = row["date_modified"] or row["date_filed"]
            if not is_recheck_due(started, row["processed_at"], current):
                continue
            stats["checked"] += 1
            entry = self.cl.get_docket_entry(row["entry_id"])
            self.process_entry(case, row["docket_id"], entry, stats=stats)
            with self.store.tx() as _:
                # Commit per entry so partial progress sticks, and advance the
                # backoff clock (process_entry skips mark_entry when nothing
                # changed).
                self.store.mark_entry_checked(row["docket_id"], row["entry_id"])

        if document_filed_after is None:
            return stats
        rows = self.store.get_bodied_document_entries_since(
            case.dockets, filed_after=document_filed_after
        )
        for row in rows:
            row["recap_documents"] = json.loads(row["recap_documents"])
            if not is_pending_document(row):
                continue
            if not is_recheck_due(row["date_filed"], row["processed_at"], current):
                continue
            stats["checked"] += 1
            entry = self.cl.get_docket_entry(row["entry_id"])
            self.process_entry(case, row["docket_id"], entry, stats=stats)
            with self.store.tx() as _:
                # On an unchanged fingerprint process_entry skips mark_entry,
                # so advance the backoff clock here (a no-op-equivalent
                # re-stamp when the entry did change).
                self.store.mark_entry_checked(row["docket_id"], row["entry_id"])
        return stats

    # --- stub repair after a summary-relevance rule change ---

    def _repair_stub_bodies(self, case: CaseConfig, docket_id: int) -> int:
        """Restore the body of stub entries that the CURRENT summary-relevance
        rules would have kept, once per rules version per docket.

        ``process_entry`` stores an entry the hearing filter skips as a
        fingerprint-only stub unless :func:`summary.is_summary_relevant`
        accepts it, and never revisits it (the fingerprint dedup and the
        docket-level last-modified cutoff both skip it). So when those rules
        start accepting entries they used to reject, existing stores keep the
        stubs — us-v-ding's returned "JURY VERDICT" (#367) was one, so the
        summary model never saw the verdict. This re-fetches the docket's
        entries from CourtListener, fills in the body of each stub that now
        qualifies (no LLM calls: the hearing filter didn't change, so there is
        nothing new to extract), flags the summary stale if any were restored,
        and records the version so it runs once. A docket with no stubs (a new
        one, say) only records the version.

        Returns the number of entries restored.
        """
        version = summary_mod.SUMMARY_RELEVANCE_RULES_VERSION
        if self.store.docket_summary_rules_version(docket_id) >= version:
            return 0
        stubs = self.store.stub_entry_ids(docket_id)
        restored = 0
        if stubs:
            log.info(
                "docket %s: re-checking %d stub entries against summary-relevance "
                "rules v%d",
                docket_id,
                len(stubs),
                version,
            )

            def check(entry: dict[str, Any]) -> None:
                nonlocal restored
                if not summary_mod.is_summary_relevant(entry):
                    return
                # Commit each restoration together with its stale flag before
                # the next CourtListener request (Copilot, PR #110): an open
                # write transaction held across slow requests would block the
                # `serve` process's webhook writes past the 5 s busy_timeout,
                # and a later failure must not leave a restored entry — no
                # longer a stub, so never retried — without its stale flag.
                with self.store.tx():
                    if self.store.restore_entry_body(
                        docket_id,
                        entry["id"],
                        description=entry.get("description"),
                        short_description=entry.get("short_description"),
                        recap_documents=compact_recap_documents(entry),
                    ):
                        self.store._flag_summary_stale_for_docket(
                            case.case_id, docket_id
                        )
                        restored += 1

            seen: set[int] = set()
            for entry in self.cl.iter_entries(docket_id, max_pages=200):
                if entry.get("id") in stubs:
                    seen.add(entry["id"])
                    check(entry)
            # iter_entries stops quietly at max_pages (200 pages of 50), so on
            # a very large docket some stubs may not have come back. Fetch
            # each one directly rather than record the version with stubs
            # unchecked — once recorded, later syncs never revisit them.
            for entry_id in sorted(stubs - seen):
                try:
                    entry = self.cl.get_docket_entry(entry_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        continue  # removed upstream; nothing left to restore
                    raise
                check(entry)
            if restored:
                log.info(
                    "docket %s: restored %d entry bodies the current rules keep",
                    docket_id,
                    restored,
                )
        # Recorded only after a clean pass, so an interrupted re-fetch retries
        # on the next sync.
        self.store.set_docket_summary_rules_version(docket_id, version)
        with self.store.tx() as _:
            pass
        return restored

    # --- polling entry point ---

    def sync_case(self, case: CaseConfig, *, reverify: bool = False) -> dict[str, int]:
        stats = {
            "stubs_restored": 0,
            "dockets_skipped": 0,
            "entries_seen": 0,
            "entries_processed": 0,
            "actions": 0,
            "verified": 0,
            "deduped": 0,
            "deduped_held": 0,
            "deduped_nearslot": 0,
            "deadlines_verified": 0,
            "auto_passed": 0,
        }
        # Did any docket in this case get past the date_modified
        # short-circuit (i.e. land new entries) this sync? When none did,
        # the store is unchanged for this case and the LLM-backed verify /
        # dedupe sweeps would re-read identical rows and — every domain
        # call pins temperature=0 — return identical verdicts. We skip
        # them in that case; see the gate below.
        any_docket_advanced = False
        for docket_id in case.dockets:
            log.info("Syncing docket %s for case %s", docket_id, case.case_id)
            # Never make a CourtListener request with a write transaction open:
            # the `serve` process shares this SQLite file and gives up after
            # its 5 s busy_timeout. A quiet docket's bump_docket_last_filing
            # (below) used to stay uncommitted into the NEXT docket's requests
            # — including the stub repair's full re-fetch (found from
            # Copilot's review of PR #110).
            with self.store.tx() as _:
                pass
            docket = self.cl.get_docket(docket_id)
            # Before the unchanged-docket short-circuit: a quiet docket is
            # exactly the one whose old stubs would otherwise never be
            # revisited.
            stats["stubs_restored"] += self._repair_stub_bodies(case, docket_id)
            docket_mod = docket.get("date_modified") or ""
            last_mod = self.store.docket_last_modified(docket_id)
            if last_mod and docket_mod and docket_mod <= last_mod:
                log.info(
                    "docket %s unchanged since %s; skipping (no API/LLM calls)",
                    docket_id,
                    last_mod,
                )
                # We've already paid the get_docket call above; capturing
                # date_last_filing here costs nothing extra and is the only
                # path that populates the column for quiet dockets after
                # the column was added.
                if docket.get("date_last_filing"):
                    self.store.bump_docket_last_filing(
                        docket_id,
                        docket["date_last_filing"],
                    )
                stats["dockets_skipped"] += 1
                continue

            # This docket cleared the short-circuit: it has new entries to
            # walk, so the verify / dedupe sweeps must run for this case.
            any_docket_advanced = True

            # Persist meta + court so process_entry has what it needs.
            self.store.upsert_docket_meta(
                docket_id,
                {
                    "court_id": docket.get("court_id"),
                    "docket_number": docket.get("docket_number"),
                    "case_name": docket.get("case_name"),
                    "absolute_url": docket.get("absolute_url"),
                    "date_last_filing": docket.get("date_last_filing"),
                },
            )
            # Commit before each request (see the top of the loop): the docket
            # meta before _ensure_court's court fetch, and the court row it
            # writes before the entry walk.
            with self.store.tx() as _:
                pass
            self._ensure_court(docket.get("court_id") or "")
            with self.store.tx() as _:
                pass
            cutoff = self.store.latest_entry_modified(docket_id)

            for entry in self.cl.iter_entries(docket_id, modified_after=cutoff):
                stats["entries_seen"] += 1
                self.process_entry(case, docket_id, entry, stats=stats)
                with self.store.tx() as _:
                    pass  # commit per entry so partial progress sticks

            # Reached only on a clean iteration through every entry. Any
            # exception that escapes the loop — including BaseException
            # subclasses like KeyboardInterrupt (Ctrl+C) and SystemExit —
            # propagates past this point without advancing the cutoff,
            # so the next sync re-walks the docket from its prior
            # last-modified value. The earlier try/except/finally form
            # only caught `Exception`, which silently let Ctrl+C bump
            # the cutoff to the docket's current value and made the
            # docket-level short-circuit on the next sync skip the
            # unprocessed entries entirely (the documented "cutoff is
            # only advanced on a clean run" invariant was broken in the
            # implementation).
            if docket_mod:
                self.store.set_docket_last_modified(docket_id, docket_mod)
                with self.store.tx() as _:
                    pass

        # End-of-case sweeps:
        #   1. Confidence pass — for each future scheduled hearing, ask the
        #      LLM whether recent docket entries support it staying on the
        #      calendar. Catches missed reschedules/cancellations and the
        #      hallucination class (rows extracted from tangentially-related
        #      entries with no actual scheduling order behind them).
        #   2. Auto-held — any 'scheduled' row whose start time is in the
        #      past flips to 'held'. starts_at_utc is already UTC, so the
        #      comparison is timezone-free.
        # Verify first so a "rescheduled to past date" outcome can't get
        # double-flipped to held by the second sweep.
        # _verify_scheduled_hearings audits BOTH future and past 'scheduled'
        # rows. There is no separate auto-held sweep: a past hearing is only
        # marked 'held' when the LLM cites a minute entry / verdict /
        # transcript / judgment-after as evidence of occurrence. Past-dated
        # rows without that evidence stay 'scheduled' — accurately
        # reflecting "the docket has not confirmed this happened" rather
        # than guessing 'held' because the calendar date passed. (Trials
        # get continued or vacated by plea without an explicit cancellation
        # entry; the auto-held heuristic was wrong by default for them.)
        #
        # GATE: skip the LLM-backed sweeps when no docket in this case
        # advanced past the short-circuit. Their inputs (the candidate
        # rows + the docket-entry context window) come entirely from the
        # store, which is unchanged when nothing landed; at temperature=0
        # the verdicts would be byte-identical to the last sync, so
        # re-running is pure cost. `serve` (webhooks) never advances a
        # docket's stored date_modified, so a webhook-touched docket
        # always fails the short-circuit on the next poll and runs its
        # sweeps then — the gate cannot strand a webhook-added row. The
        # `reverify` override forces the sweeps regardless, for the two
        # cases where store rows changed WITHOUT a docket advancing:
        # after a verify-prompt / model change, and after an out-of-band
        # store edit (scripts/reprocess_entries.py,
        # scripts/classify_significance.py).
        if reverify or any_docket_advanced:
            stats["verified"] = self._verify_scheduled_hearings(case)
            # Run dedupe AFTER verify so any RESCHEDULE_HEARING / CANCEL_HEARING from verify
            # gets a chance to clear concurrency before we ask the LLM to
            # resolve it.
            stats["deduped"] = self._dedupe_concurrent_hearings(case)
            # Held-row dedup is a separate sweep: two `held` rows on the
            # same logical PACER docket at the same UTC slot cannot be
            # legitimate (the court physically can't have held two hearings
            # simultaneously), so we merge them deterministically without an
            # LLM call. The motivating case is cross-CourtListener-sibling drift —
            # didenko's `sentencing-didenko` (from CourtListener docket A) and
            # `sentencing-didenko-2` (from CourtListener docket B) at the same UTC slot
            # were created by the per-entry extractor allocating a fresh
            # key on the new sibling instead of reusing the existing key.
            stats["deduped_held"] = self._dedupe_concurrent_held_hearings(case)
            # Near-slot dedup runs LAST of the hearing sweeps: the exact-slot
            # sweeps above have already merged identical-slot dups, so this
            # only sees the NEAR-slot key-drift the extractor produces (same
            # court day at a different time; a once-only proceeding at a
            # slightly different date) — LLM-gated, so a genuine two-distinct-
            # hearings-same-day pair is kept.
            stats["deduped_nearslot"] = self._dedupe_nearslot_hearings(case)
            stats["deadlines_verified"] = self._verify_pending_deadlines(case)
        # _auto_mark_passed_stale runs UNCONDITIONALLY — it is the one
        # sweep driven by the wall clock rather than by docket changes
        # (it flips a 'pending' deadline to 'passed' once its due date
        # elapses) and it makes no LLM call. Gating it would leave a
        # deadline on a quiet docket stuck at 'pending' forever after its
        # date passed.
        stats["auto_passed"] = self._auto_mark_passed_stale(case.case_id)
        return stats

    def _docket_record_ids(self, docket_id: int) -> list[int]:
        """Every CourtListener record of ``docket_id``'s logical PACER docket
        (same ``docket_number`` + ``court_id``), ``docket_id`` first.

        Reads only the local ``dockets`` table — no CourtListener request.
        Falls back to ``[docket_id]`` when the docket's number or court isn't
        cached.
        """
        meta = self.store.get_docket_meta(docket_id) or {}
        docket_number = meta.get("docket_number")
        court_id = meta.get("court_id")
        if not docket_number or not court_id:
            return [docket_id]
        group = self.store.get_docket_group_ids(docket_number, court_id)
        return [docket_id, *(d for d in group if d != docket_id)]

    def _verify_context_entries(
        self,
        docket_id: int,
        target_date_utc: Optional[str],
        source_entry_ids: Optional[list[int]] = None,
    ) -> list[dict[str, Any]]:
        """Docket entries to hand the verify-pass LLM for one hearing.

        Combines three sets, de-duplicated by entry id:

        1. The 15 most-recent hearing-relevant entries — "what's happening
           now" (continuances, reschedules, the current posture).
        2. Hearing-relevant entries filed AROUND the hearing's own date —
           where the entry that records its OUTCOME lives (a minute entry,
           verdict, transcript, or judgment is filed on or shortly after the
           hearing). On a docket that kept moving afterward those entries
           fall outside set 1, so without this the verify LLM cannot cite
           the evidence it needs to MARK_HELD and the row wrongly stays
           'scheduled'. For a FUTURE hearing the window is in the future and
           returns nothing, so this only adds signal for past-dated rows.
        3. The hearing's SOURCE entries (``source_entry_ids``) — the docket
           entries that originally allocated the row. Without these the
           model's DELETE_HALLUCINATION rule ("you've seen the original
           source entry and concluded it does NOT actually schedule this
           hearing") is unsatisfiable when the scheduling order is older
           than the recent window AND outside the around-date window, and
           the model breaks the rule rather than picking UNCLEAR. The
           McGonigal-trial regression — a 2024 jury trial scheduled by an
           older order, then mooted by a plea without a formal vacatur
           entry, that the verify pass marked DELETE_HALLUCINATION because
           the scheduling order wasn't visible — is the canonical case.
           Including source entries makes the rule satisfiable; the
           matching deterministic guard in :meth:`_apply_verify_action`
           enforces the rule the other way (downgrade
           DELETE_HALLUCINATION to UNCLEAR if any source entry was
           absent from what the LLM saw, which can still happen if a
           source row was deleted or its id is malformed).

        All three sets are read from EVERY CourtListener record of the row's
        logical PACER docket, not just the record the row sits on.
        CourtListener can split one docket across several records (bug #7345),
        and the extractor files a proceeding's later entries under whichever
        record they arrived on. Reading one record hid the adjournment orders
        and the minute entry for us-v-tymoshchuk's Stryzhak sentencing
        (E.D.N.Y. 1:23-cr-00324, records 70029216 and 70701403): the verify
        LLM found "no docket entry vacating" the 8/11 date and REINSTATEd the
        cancelled row. For an unsplit docket this is the same three queries
        as before.

        This widens what the LLM can SEE; it does not loosen the bar for
        marking a hearing held — the prompt still requires a cited record.
        """
        start = end = None
        if target_date_utc:
            try:
                anchor_date = datetime.fromisoformat(
                    target_date_utc.replace("Z", "+00:00")
                ).date()
            except ValueError:
                anchor_date = None
            if anchor_date is not None:
                start = (
                    anchor_date - timedelta(days=_VERIFY_OUTCOME_LOOKBACK_DAYS)
                ).isoformat()
                end = (
                    anchor_date + timedelta(days=_VERIFY_OUTCOME_WINDOW_DAYS)
                ).isoformat()

        recent: list[dict[str, Any]] = []
        near: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        for record_id in self._docket_record_ids(docket_id):
            recent += self.store.get_recent_relevant_entries(
                record_id, "9999-12-31T00:00:00", limit=15
            )
            if start is not None and end is not None:
                near += self.store.get_relevant_entries_in_date_range(
                    record_id, start, end, limit=20
                )
            if source_entry_ids:
                sources += self.store.get_entries_by_ids(record_id, source_entry_ids)

        seen: set[int] = set()
        merged: list[dict[str, Any]] = []
        for entry in (*recent, *near, *sources):
            eid = entry["entry_id"]  # always present from the store query
            if eid in seen:
                continue
            seen.add(eid)
            merged.append(entry)
        # Newest-first by filing date so the LLM reads them in a coherent order.
        merged.sort(key=lambda e: e.get("date_filed") or "", reverse=True)
        return merged

    def _verify_scheduled_hearings(self, case: CaseConfig) -> int:
        """Audit non-terminal hearings against recent docket entries.

        Returns the number of hearings whose row was modified by the audit.

        Scope: every ``scheduled`` row (past and future) plus every PAST
        ``cancelled`` row. The action grid:

        - For ``scheduled`` rows the LLM returns CONFIRM (no-op),
          RESCHEDULE_HEARING, CANCEL_HEARING, MARK_HELD, DELETE_HALLUCINATION, or
          UNCLEAR. Past-dated rows require explicit evidence
          (minute entry / verdict / transcript / judgment-after) for
          MARK_HELD — date-passed alone is not enough. Trials and other
          hearings can pass their scheduled date without an explicit
          cancellation entry, so UNCLEAR (no change) is the correct
          default for past rows the docket doesn't confirm.

        - For PAST ``cancelled`` rows the LLM additionally returns
          REINSTATE when the cancellation isn't supported by docket
          evidence (no vacatur entry, no plea agreement, no dismissal —
          just an absence of activity that a prior LLM misread as
          cancellation). The caller flips the row back to ``scheduled``
          so the next sync can MARK_HELD it on real evidence or leave it
          UNCLEAR. This catches the inverse-Moucka failure mode where a
          live trial got falsely marked cancelled.

          Future cancelled rows are NOT verified — a deliberately
          cancelled future hearing should stay cancelled until something
          actively un-cancels it.
        """
        from . import llm as llm_mod

        now_iso = datetime.now(timezone.utc).isoformat()
        rows = self.store.conn.execute(
            """
            SELECT * FROM hearings
            WHERE case_id=?
              AND starts_at_utc IS NOT NULL
              AND (
                status='scheduled'
                OR (status='cancelled' AND starts_at_utc < ?)
              )
            """,
            (case.case_id, now_iso),
        ).fetchall()
        if not rows:
            return 0

        n_changed = 0
        for r in rows:
            hearing = Store._row_to_hearing(r)

            docket_id = hearing.get("docket_id")
            if not docket_id:
                continue
            meta = self.ensure_docket_cached(docket_id)
            court_id = meta.get("court_id") or ""
            tz = tz_for(court_id)

            recent = self._verify_context_entries(
                docket_id,
                hearing.get("starts_at_utc"),
                source_entry_ids=hearing.get("source_entry_ids"),
            )
            action = llm_mod.verify_hearing(
                case_name=case.name,
                court_id=court_id,
                court_tz=tz,
                hearing=hearing,
                recent_entries=recent,
            )
            if self._apply_verify_action(
                case, docket_id, tz, hearing, action, recent_entries=recent
            ):
                n_changed += 1
        if n_changed:
            self.store.conn.commit()
        return n_changed

    @staticmethod
    def _delete_hallucination_allowed(
        row_label: str,
        case_id: str,
        key: Optional[str],
        source_entry_ids: list[int],
        recent_entries: list[dict[str, Any]],
    ) -> bool:
        """Deterministic guard: only allow DELETE_HALLUCINATION when the
        verify-pass LLM was shown every one of the row's source entries.

        The model's rule (from VERIFY_SYSTEM_PROMPT) is "only emit
        DELETE_HALLUCINATION when you've SEEN the original source entry
        and concluded it does NOT actually schedule this hearing." When
        the source entry isn't in the recent_entries the model saw, the
        rule is unsatisfiable: the model can't have read what it didn't
        receive. At temperature=0 the model breaks the rule anyway —
        the McGonigal trial regression (a 2024 jury trial scheduled by
        a 2023 order that fell outside both the recent and around-date
        windows, then mooted by a plea without a vacatur entry) was
        emitted as DELETE_HALLUCINATION because the model saw no
        scheduling evidence and concluded the row was hallucinated. The
        Fix #2 context enrichment now always passes source entries into
        the context, but a source row could still be missing for
        legitimate reasons (the row was deleted from the local store,
        the source_entry_ids list is malformed, the entries query
        returned fewer rows than requested). This guard makes the
        contract explicit: if any source entry was absent from what the
        model saw, the verdict is downgraded to UNCLEAR (no-op,
        WARN-logged) regardless of what the LLM emitted.

        An empty ``source_entry_ids`` list is vacuously satisfied — the
        guard returns True. (A row with no source entries is suspicious
        regardless of which verdict the model emits, but that's a
        separate concern; this guard only checks "did the model see
        what it claims to have seen.")
        """
        if not source_entry_ids:
            return True
        shown = {e["entry_id"] for e in recent_entries}
        missing = [eid for eid in source_entry_ids if eid not in shown]
        if not missing:
            return True
        log.warning(
            "verify-pass rejecting DELETE_HALLUCINATION on %s: model didn't see "
            "source entries %s for case=%s key=%r — downgrading to UNCLEAR",
            row_label,
            missing,
            case_id,
            key,
        )
        return False

    def _apply_verify_action(
        self,
        case: CaseConfig,
        docket_id: int,
        tz: str,
        hearing: dict[str, Any],
        action: dict[str, Any],
        recent_entries: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """Apply a single verify-pass action to the hearing row.

        Returns True if the row changed. Uses the same upsert path as the
        regular extraction pipeline so source_entry_ids and audit fields
        stay consistent.

        ``recent_entries`` is the same context payload that was sent to
        the LLM, used by the DELETE_HALLUCINATION guard to verify the
        model saw what its rule says it must have seen. Defaults to
        ``None``/empty so the guard is permissive when no context was
        recorded (any non-default test path); production always passes
        the real context.
        """
        atype = (action.get("type") or "UNCLEAR").upper()
        if atype in ("CONFIRM", "UNCLEAR"):
            return False

        merged = dict(hearing)
        sources = list(hearing.get("source_entry_ids") or [])
        audit_note: Optional[str] = None

        if atype == "CANCEL_HEARING":
            merged.update(status="cancelled")
            audit_note = action.get("reason") or "Cancelled per recent docket entries"
        elif atype == "DELETE_HALLUCINATION":
            if not self._delete_hallucination_allowed(
                "hearing",
                case.case_id,
                hearing.get("hearing_key"),
                sources,
                recent_entries or [],
            ):
                return False
            # Don't actually delete — preserve the audit trail by marking
            # cancelled with an explanatory note. Renderers skip cancelled
            # rows so the calendar shows the right thing.
            merged.update(status="cancelled")
            audit_note = action.get("reason") or "No docket entry supports this hearing"
        elif atype == "MARK_HELD":
            # Same date-proximity rule as the per-entry MARK_HELD path: a
            # held record more than 2 days from the row's own date is a
            # different proceeding (or the row's date was moved), not
            # evidence THIS row happened — e.g. the verify pass citing the
            # May trial minute entries to mark a superseded February trial
            # row held (us-v-akhter trial-akhter-3).
            if not _mark_held_date_matches(action, hearing):
                log.warning(
                    "verify MARK_HELD date mismatch: case=%s key=%r "
                    "starts=%s action_local_date=%s — leaving row alone",
                    case.case_id,
                    hearing.get("hearing_key"),
                    hearing.get("starts_at_utc"),
                    action.get("local_date"),
                )
                return False
            merged.update(status="held")
        elif atype == "REINSTATE":
            # Issued for a 'cancelled' row whose cancellation is not
            # supported by an explicit docket entry. Revert to
            # 'scheduled' so the next verify pass can MARK_HELD it on
            # real evidence (or leave it UNCLEAR if the outcome still
            # isn't documented). The McGonigal-shape regression — a
            # past trial row marked cancelled even though the case
            # continued to be actively briefed after the trial date —
            # is the canonical case.
            merged.update(status="scheduled")
            audit_note = action.get("reason") or (
                "Cancellation not supported by docket; reinstated to scheduled"
            )
        elif atype == "RESCHEDULE_HEARING":
            local_date = action.get("local_date")
            local_time = action.get("local_time")
            if not local_date:
                log.warning(
                    "verify RESCHEDULE_HEARING without local_date: case=%s key=%r",
                    case.case_id,
                    hearing.get("hearing_key"),
                )
                return False
            convert_tz = hearing.get("timezone") or tz
            merged["starts_at_utc"] = _local_to_utc(local_date, local_time, convert_tz)
            audit_note = action.get("reason") or "Rescheduled per recent docket entries"
        else:
            log.warning(
                "verify-pass unknown action type %s for case=%s key=%r",
                atype,
                case.case_id,
                hearing.get("hearing_key"),
            )
            return False

        # Audit text lands in `audit_notes`, NOT `notes`. The split is
        # essential: the verify-pass LLM is fed `notes` as docket
        # context but NEVER `audit_notes`, so it cannot read its own
        # prior conclusions and self-confirm. The McGonigal trial
        # regression — a row marked 'cancelled' by an earlier pass whose
        # synthesized "[Trial vacated by guilty plea...]" line then read
        # like docket testimony on the next sync — is the canonical
        # circular-reasoning shape this column split eliminates.
        if audit_note is not None:
            merged["audit_notes"] = _append_audit_line(
                hearing.get("audit_notes"),
                "verify-pass",
                audit_note,
            )
        log.info(
            "verify-pass applying %s case=%s key=%r reason=%s",
            atype,
            case.case_id,
            hearing.get("hearing_key"),
            (action.get("reason") or "")[:120],
        )
        merged["source_entry_ids"] = sources
        self.store.upsert_hearing(merged)
        return True

    def _dedupe_concurrent_hearings(self, case: CaseConfig) -> int:
        """Resolve future scheduled hearings sharing (docket_id, starts_at_utc).

        A single court cannot hold two hearings on one docket at the same
        date and time, so equal ``(docket_id, starts_at_utc)`` across
        ``status='scheduled'`` rows is a signal the per-entry extractor
        split one logical event across keys (e.g. a stipulation said
        "Hearing on Motion for Summary Judgment" and the signed order
        called it "Motion Hearing" — same slot, two ``hearing_key``s).
        The verify pass operates on one row in isolation and has no view
        of sibling future hearings; this sweep closes that gap.

        For each cluster the LLM returns MERGE_INTO (DELETE duplicates,
        merge their source_entry_ids into the target row, append their
        keys to the target's audit_notes) or KEEP_BOTH / UNCLEAR (no-op
        — used for the rare case where two distinct proceedings really
        are scheduled back-to-back at the same time). Returns the count
        of rows deleted by merge.
        """
        from . import llm as llm_mod

        clusters = self.store.find_concurrent_hearing_clusters(case.case_id)
        if not clusters:
            return 0

        n_merged = 0
        for cluster in clusters:
            # find_concurrent_hearing_clusters guarantees docket_id NOT
            # NULL via its SQL filter — no defensive check needed here.
            docket_id = cluster[0]["docket_id"]
            meta = self.ensure_docket_cached(docket_id)
            court_id = meta.get("court_id") or ""
            tz = tz_for(court_id)
            action = llm_mod.resolve_duplicate_hearings(
                case_name=case.name,
                court_id=court_id,
                court_tz=tz,
                cluster=cluster,
                recent_entries=self._cluster_recent_entries(cluster),
            )
            n_merged += self._apply_dedupe_action(case, cluster, action)

        if n_merged:
            self.store.conn.commit()
        return n_merged

    def _apply_dedupe_action(
        self,
        case: CaseConfig,
        cluster: list[dict[str, Any]],
        action: dict[str, Any],
        *,
        source: str = "dedupe",
        prefer_canonical: bool = True,
    ) -> int:
        """Apply one MERGE_INTO / KEEP_BOTH / UNCLEAR action to a cluster.

        ``source`` is the audit-trail writer tag recorded on the surviving
        row ("dedupe" for the exact-slot scheduled sweep, "dedupe-nearslot"
        for the near-slot sweep) so a future reader can tell which sweep
        absorbed the siblings.

        ``prefer_canonical`` re-points a base/base-N merge onto the
        suffix-free ``base``. Safe ONLY for the EXACT-slot sweeps, where the
        two rows are the same date+time and the choice is purely cosmetic. The
        near-slot sweep passes False because there the rows sit at DIFFERENT
        dates and which one survives is semantic (a singular cross-date merge
        must keep the HELD date, which may be the ``-N`` row) — the LLM's
        target choice encodes that and must not be overridden.

        Returns the number of rows that were absorbed (merged into and
        then deleted in favor of the target).
        """
        atype = (action.get("type") or "UNCLEAR").upper()
        if atype != "MERGE_INTO":
            log.info(
                "%s: keys=%s -> %s reason=%r",
                source,
                [h.get("hearing_key") for h in cluster],
                atype,
                (action.get("reason") or "")[:120],
            )
            return 0

        target_key = action.get("target_key")
        target = next(
            (h for h in cluster if h.get("hearing_key") == target_key),
            None,
        )
        if not target:
            log.warning(
                "dedupe MERGE_INTO target_key %r not in cluster %s: leaving cluster alone",
                target_key,
                [h.get("hearing_key") for h in cluster],
            )
            return 0

        # A held row is the record of when a proceeding actually happened.
        # The near-slot sweep's once-only tier mixes held and scheduled rows;
        # a merge INTO a scheduled row there would delete that record and keep
        # a stale date, so refuse it and leave the cluster for the next sync.
        if target.get("status") != "held" and any(
            h.get("status") == "held" for h in cluster
        ):
            log.warning(
                "%s MERGE_INTO target_key %r is %r but the cluster has a held "
                "row %s: leaving cluster alone",
                source,
                target_key,
                target.get("status"),
                [h.get("hearing_key") for h in cluster if h.get("status") == "held"],
            )
            return 0

        # Prefer the suffix-free canonical key as the survivor when the cluster
        # holds both `base` and `base-<digits>`: the LLM tends to pick the
        # `-N` row (it carries more source_entry_ids), but keeping the drift
        # suffix is exactly the "Sentencing Lytvynenko 2" artifact. Re-point
        # the merge at `base` so the survivor (and its key-derived title /
        # ICS UID / event ids) is clean. No-op when no base/base-N pair exists.
        canonical = (
            _canonical_drift_key([h["hearing_key"] for h in cluster])
            if prefer_canonical
            else None
        )
        if canonical and canonical != target_key:
            target = next(h for h in cluster if h.get("hearing_key") == canonical)
            target_key = canonical

        # Merge source_entry_ids from all duplicates into the target.
        merged_sources: list[Any] = list(target.get("source_entry_ids") or [])
        seen: set[Any] = set(merged_sources)
        sibling_keys: list[str] = []
        for dup in cluster:
            dup_key = dup["hearing_key"]
            if dup_key == target_key:
                continue
            sibling_keys.append(dup_key)
            for sid in dup.get("source_entry_ids") or []:
                if sid not in seen:
                    seen.add(sid)
                    merged_sources.append(sid)
        target["source_entry_ids"] = merged_sources

        # Notes: the target was chosen for key descriptiveness / source count,
        # which says nothing about which row actually describes the proceeding.
        # If an absorbed sibling's notes record what happened and the target's
        # don't, adopt the sibling's so the survivor carries the account of the
        # proceeding rather than a pre-hearing setup notice.
        better_notes = _best_proceeding_notes(target, cluster)
        if better_notes is not None:
            target["notes"] = better_notes

        # Title: when the survivor's title is just its key title-cased, adopt
        # an absorbed sibling's explicit title rather than carrying a
        # key-derived one (the survivor key is canonical by now, so its own
        # derived title is already clean; this only upgrades to a real title
        # the LLM wrote on a sibling).
        better_title = _best_dedupe_title(target, cluster)
        if better_title is not None:
            target["title"] = better_title

        # Record absorbed sibling keys + the LLM's reason on the
        # canonical's audit_notes so the audit trail of WHICH keys were
        # absorbed (and why) survives the sibling deletions.
        reason = action.get("reason") or f"Duplicate of {target_key}"
        target["audit_notes"] = _append_audit_line(
            target.get("audit_notes"),
            source,
            f"Absorbed sibling key(s) {', '.join(sibling_keys)}: {reason}",
        )
        self.store.upsert_hearing(target)

        # Delete each duplicate outright. Earlier behavior flipped them
        # to status='cancelled', which inflated H_canc deviation in the
        # provider scorer (each absorbed sibling counted as a spurious
        # cancellation even though it was just a key-drift artifact).
        n_deleted = 0
        for dup in cluster:
            dup_key = dup["hearing_key"]
            if dup_key == target_key:
                continue
            self.store.delete_hearing(case.case_id, dup_key)
            n_deleted += 1

        log.info(
            "%s: absorbed %d hearing(s) into %r on docket %s (case=%s)",
            source,
            n_deleted,
            target_key,
            target.get("docket_id"),
            case.case_id,
        )
        return n_deleted

    def _dedupe_concurrent_held_hearings(self, case: CaseConfig) -> int:
        """Merge held hearings sharing the same logical PACER slot.

        Two ``status='held'`` rows on the same logical PACER docket at
        the same UTC slot are unambiguously a key-drift duplicate — a
        court cannot have physically held two hearings simultaneously,
        so the per-entry extractor must have allocated two different
        ``hearing_key`` values for one logical event. Common cause:
        cross-CourtListener-sibling drift (the didenko sentencing-didenko vs
        sentencing-didenko-2 shape) where the per-entry extractor on
        the newly-synced sibling didn't reuse the existing key it was
        given in ``known_hearings``.

        Resolution is deterministic — no LLM call needed:
        - Canonical row = most ``source_entry_ids`` (more sync passes
          built up its audit trail), tie-broken by oldest
          ``last_updated`` (the original row), tie-broken by
          ``hearing_key`` alphabetically (stable ordering).
        - Merge sibling rows' ``source_entry_ids`` into the canonical,
          AND append the absorbed sibling key(s) to the canonical's
          ``audit_notes`` so the audit trail of WHICH keys were absorbed
          stays attached to the surviving row.
        - DELETE the sibling rows outright. Earlier behavior flipped
          siblings to ``status='cancelled'`` and kept the row, which
          inflated H_canc deviation in the provider scorer (each
          collapsed sibling counted as a spurious cancellation even
          though it was just a key-drift artifact, never a real
          court-ordered cancellation). The audit trail now lives on
          the canonical row instead of being split across the sibling.

        Returns the count of rows deleted.
        """
        clusters = self.store.find_concurrent_held_hearing_clusters(case.case_id)
        if not clusters:
            return 0

        n_deleted = 0
        for cluster in clusters:
            # Prefer the suffix-free canonical key when the cluster holds both
            # `base` and `base-<digits>` (cross-record drift), so the survivor
            # isn't a `-N` artifact. Otherwise fall back to: higher
            # source_entry_ids count first, oldest last_updated next, then
            # alphabetical hearing_key for a stable tie-break.
            canonical = _canonical_drift_key([h["hearing_key"] for h in cluster])

            def _rank(h: dict[str, Any], canonical: Optional[str] = canonical) -> tuple:
                is_canonical = 0 if h.get("hearing_key") == canonical else 1
                n = len(h.get("source_entry_ids") or [])
                return (
                    is_canonical,
                    -n,
                    h.get("last_updated") or "",
                    h.get("hearing_key") or "",
                )

            ranked = sorted(cluster, key=_rank)
            target = ranked[0]
            target_key = target.get("hearing_key")
            slot = target.get("starts_at_utc")
            # Merge source_entry_ids from siblings into the canonical.
            merged_sources: list[Any] = list(target.get("source_entry_ids") or [])
            seen: set[Any] = set(merged_sources)
            for dup in ranked[1:]:
                for sid in dup.get("source_entry_ids") or []:
                    if sid not in seen:
                        seen.add(sid)
                        merged_sources.append(sid)
            target["source_entry_ids"] = merged_sources
            # Adopt an absorbed sibling's proceeding-record notes when the
            # canonical's notes don't describe the proceeding — same reasoning
            # as the LLM-gated sweep: the canonical is picked by source count /
            # recency, not by which row records what happened.
            better_notes = _best_proceeding_notes(target, cluster)
            if better_notes is not None:
                target["notes"] = better_notes
            better_title = _best_dedupe_title(target, cluster)
            if better_title is not None:
                target["title"] = better_title
            # Record the absorbed sibling keys on the canonical's
            # audit_notes so the audit trail of WHICH keys were absorbed
            # stays attached to the surviving row after the siblings are
            # deleted.
            sibling_keys: list[str] = [dup["hearing_key"] for dup in ranked[1:]]
            target["audit_notes"] = _append_audit_line(
                target.get("audit_notes"),
                "dedupe-held",
                f"Absorbed sibling key(s) {', '.join(sibling_keys)} at same UTC slot {slot}",
            )
            self.store.upsert_hearing(target)

            for dup in ranked[1:]:
                self.store.delete_hearing(case.case_id, dup["hearing_key"])
                n_deleted += 1
            log.info(
                "dedupe-held: absorbed %d hearing(s) into %r at %s (case=%s)",
                len(ranked) - 1,
                target_key,
                slot,
                case.case_id,
            )

        # Unconditional commit: the early-return at the top of this
        # function guarantees we only reach here when `clusters` was
        # non-empty, which means at least one row was deleted.
        # Guarding on `n_deleted` would be dead code (the AGENTS.md
        # testing philosophy treats unreachable defensive code as a
        # test smell).
        self.store.conn.commit()
        return n_deleted

    def _cluster_recent_entries(
        self, cluster: list[dict[str, Any]], limit: int = 15
    ) -> list[dict[str, Any]]:
        """Recent hearing-relevant entries for a dedupe resolver call, drawn
        from EVERY CourtListener docket record the cluster's rows sit on.

        The dedupe sweeps cluster by logical PACER docket, so one cluster can
        span the records CourtListener split a docket into (bug #7345). The
        evidence for the merge — the adjournment orders and the minute entry
        of the date the proceeding was actually held — often sits only on the
        record holding the drifted ``-N`` row (us-v-tymoshchuk, E.D.N.Y.
        1:23-cr-00324, records 70029216 and 70701403). Reading only the first
        row's record would hide it. Up to ``limit`` entries per record,
        de-duplicated, newest filing first; for a single-record cluster this
        is exactly that record's ``limit`` most recent entries.
        """
        docket_ids = list(dict.fromkeys(h["docket_id"] for h in cluster))
        if len(docket_ids) == 1:
            return self.store.get_recent_relevant_entries(
                docket_ids[0], "9999-12-31T00:00:00", limit=limit
            )
        merged: dict[int, dict[str, Any]] = {}
        for docket_id in docket_ids:
            for e in self.store.get_recent_relevant_entries(
                docket_id, "9999-12-31T00:00:00", limit=limit
            ):
                merged.setdefault(e["entry_id"], e)
        return sorted(
            merged.values(),
            key=lambda e: (e.get("date_filed") or "", e["entry_id"]),
            reverse=True,
        )

    def _dedupe_nearslot_hearings(self, case: CaseConfig) -> int:
        """Resolve NEAR-slot duplicate hearings the exact-slot sweeps miss.

        The per-entry extractor (Gemini especially) allocates a fresh
        ``hearing_key`` for a proceeding it already has at a NEAR slot — the
        same court day at a different time (a date-only midnight row + a timed
        row of one proceeding), or the same once-only proceeding (sentencing /
        arraignment / change-of-plea / initial-appearance) recorded at both its
        scheduled date and the date it was actually held. Those render TWICE on
        subscriber calendars, and the exact-slot sweeps above — which require an
        identical ``starts_at_utc`` — don't catch them.

        ``Store.find_nearslot_hearing_clusters`` surfaces the candidates; each
        goes to the LLM resolver. MERGE_INTO DELETEs the absorbed rows and folds
        their ``source_entry_ids`` into the target (with a ``[dedupe-nearslot]``
        audit line); KEEP_BOTH / UNCLEAR are no-ops. This stays LLM-gated rather
        than deterministic precisely because a court CAN hold two DIFFERENT
        hearings on one day at different times — only the model (seeing the
        titles + docket text) should decide. Runs AFTER the exact-slot sweeps.
        Returns the count of rows deleted by merge.
        """
        from . import llm as llm_mod

        clusters = self.store.find_nearslot_hearing_clusters(case.case_id)
        if not clusters:
            return 0

        # find_nearslot_hearing_clusters returns DISJOINT clusters (its
        # singular-type tier skips rows the same-date tier already claimed), so
        # a row never appears in two clusters — no cross-cluster
        # already-absorbed bookkeeping is needed here.
        n_merged = 0
        for cluster in clusters:
            docket_id = cluster[0]["docket_id"]
            meta = self.ensure_docket_cached(docket_id)
            court_id = meta.get("court_id") or ""
            tz = tz_for(court_id)
            action = llm_mod.resolve_duplicate_hearings(
                case_name=case.name,
                court_id=court_id,
                court_tz=tz,
                cluster=cluster,
                recent_entries=self._cluster_recent_entries(cluster),
            )
            n_merged += self._apply_dedupe_action(
                case,
                cluster,
                action,
                source="dedupe-nearslot",
                prefer_canonical=False,
            )

        if n_merged:
            self.store.conn.commit()
        return n_merged

    def _verify_pending_deadlines(self, case: CaseConfig) -> int:
        """Audit every future pending deadline against recent docket entries.

        Mirrors :meth:`_verify_scheduled_hearings` for filing deadlines:
        catches missed extensions, vacaturs, and the hallucination class.
        Returns the count of rows modified.
        """
        from . import llm as llm_mod

        now_iso = datetime.now(timezone.utc).isoformat()
        rows = self.store.conn.execute(
            "SELECT * FROM deadlines "
            "WHERE case_id=? AND status='pending' "
            "AND due_at_utc IS NOT NULL AND due_at_utc >= ?",
            (case.case_id, now_iso),
        ).fetchall()
        if not rows:
            return 0

        n_changed = 0
        for r in rows:
            d = Store._row_to_deadline(r)

            docket_id = d.get("docket_id")
            if not docket_id:
                continue
            meta = self.ensure_docket_cached(docket_id)
            court_id = meta.get("court_id") or ""
            tz = tz_for(court_id)

            recent = self._verify_context_entries(
                docket_id,
                d.get("due_at_utc"),
                source_entry_ids=d.get("source_entry_ids"),
            )
            action = llm_mod.verify_deadline(
                case_name=case.name,
                court_id=court_id,
                court_tz=tz,
                deadline=d,
                recent_entries=recent,
            )
            if self._apply_verify_deadline_action(
                case, docket_id, tz, d, action, recent_entries=recent
            ):
                n_changed += 1
        if n_changed:
            self.store.conn.commit()
        return n_changed

    def _apply_verify_deadline_action(
        self,
        case: CaseConfig,
        docket_id: int,
        tz: str,
        deadline: dict[str, Any],
        action: dict[str, Any],
        recent_entries: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        atype = (action.get("type") or "UNCLEAR").upper()
        if atype in ("CONFIRM", "UNCLEAR"):
            return False

        merged = dict(deadline)
        sources = list(deadline.get("source_entry_ids") or [])
        audit_note: Optional[str] = None

        if atype == "CANCEL_HEARING":
            merged["status"] = "cancelled"
            audit_note = action.get("reason") or "Vacated per recent docket entries"
        elif atype == "DELETE_HALLUCINATION":
            if not self._delete_hallucination_allowed(
                "deadline",
                case.case_id,
                deadline.get("deadline_key"),
                sources,
                recent_entries or [],
            ):
                return False
            merged["status"] = "cancelled"
            audit_note = (
                action.get("reason") or "No docket entry supports this deadline"
            )
        elif atype == "MARK_FILED":
            merged["status"] = "met"
        elif atype == "RESCHEDULE_HEARING":
            local_date = action.get("local_date")
            if not local_date:
                log.warning(
                    "verify_deadline RESCHEDULE_HEARING without local_date: case=%s key=%r",
                    case.case_id,
                    deadline.get("deadline_key"),
                )
                return False
            convert_tz = deadline.get("timezone") or tz
            merged["due_at_utc"] = _deadline_local_to_utc(
                local_date, action.get("local_time"), convert_tz
            )
            audit_note = action.get("reason") or "Extended per recent docket entries"
        else:
            log.warning(
                "verify_deadline unknown action type %s: case=%s key=%r",
                atype,
                case.case_id,
                deadline.get("deadline_key"),
            )
            return False

        if audit_note is not None:
            merged["audit_notes"] = _append_audit_line(
                deadline.get("audit_notes"),
                "verify-pass",
                audit_note,
            )
        log.info(
            "verify_deadline applying %s case=%s key=%r reason=%s",
            atype,
            case.case_id,
            deadline.get("deadline_key"),
            (action.get("reason") or "")[:120],
        )
        merged["source_entry_ids"] = sources
        self.store.upsert_deadline(merged)
        return True

    def mark_passed_deadlines(self, case_ids: Iterable[str]) -> list[str]:
        """Run the past-due deadline sweep over several cases.

        Public wrapper over :meth:`_auto_mark_passed_stale` for callers outside
        the polling path — specifically the webhook receiver, which processes
        entries but never reaches ``sync_case``'s end-of-case sweeps. Returns
        the case ids that had at least one row flipped, so the caller can
        re-render exactly the affected calendars (a ``pending`` deadline
        renders as a scheduled event and a ``passed`` one as a held event, so
        the flip does change what subscribers see).
        """
        flipped: list[str] = []
        for case_id in case_ids:
            if self._auto_mark_passed_stale(case_id):
                flipped.append(case_id)
        return flipped

    def _auto_mark_passed_stale(self, case_id: str) -> int:
        """Flip past-dated 'pending' deadlines to 'passed'. Returns count flipped.

        Mirrors :meth:`_auto_mark_held_stale` for hearings: ``due_at_utc`` is
        UTC and the server clock is UTC, so the comparison is timezone-free.
        If a later entry shows the filing was actually made, MARK_FILED on a
        subsequent sync flips the row to 'met'; otherwise it stays 'passed'
        and the operator knows to go check PACER.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = self.store.conn.execute(
            "SELECT case_id, deadline_key, due_at_utc FROM deadlines "
            "WHERE case_id=? AND status='pending' "
            "AND due_at_utc IS NOT NULL AND due_at_utc < ?",
            (case_id, now_iso),
        ).fetchall()
        n = 0
        for r in rows:
            log.info(
                "auto-marking deadline passed: case=%s key=%r due=%s",
                r["case_id"],
                r["deadline_key"],
                r["due_at_utc"],
            )
            self.store.conn.execute(
                "UPDATE deadlines SET status='passed', last_updated=? "
                "WHERE case_id=? AND deadline_key=?",
                (now_iso, r["case_id"], r["deadline_key"]),
            )
            n += 1
        if n:
            self.store.conn.commit()
        return n

    def _insert_terminal_hearing(
        self,
        case: CaseConfig,
        docket_id: int,
        tz: str,
        entry: dict[str, Any],
        action: dict[str, Any],
        *,
        status: str,
        prev_sources: list[int],
    ) -> None:
        """Insert a brand-new hearing directly into a terminal status.

        Used when CANCEL_HEARING or MARK_HELD targets a hearing_key that isn't in
        the store — typically because its original scheduling entry was
        filtered out by the prefilter, but a later memo/minute entry
        explicitly tells us a hearing existed and is now adjourned/held.
        Preserves the audit trail without depending on the LLM emitting
        an ADD_HEARING-then-CANCEL_HEARING pair.
        """
        local_date = action.get("local_date")
        local_time = action.get("local_time")
        starts_utc = _local_to_utc(local_date, local_time, tz)
        duration = action.get("duration_minutes") or _default_duration(
            action.get("hearing_type"), bool(local_time)
        )
        self.store.upsert_hearing(
            {
                "case_id": case.case_id,
                "hearing_key": action["hearing_key"],
                "title": action.get("title")
                or self._hearing_fallback_title(case.case_id, action["hearing_key"]),
                "starts_at_utc": starts_utc,
                "duration_minutes": duration,
                "timezone": tz,
                "location": action.get("location"),
                "judge": action.get("judge"),
                "notes": action.get("notes"),
                "dial_in": action.get("dial_in"),
                "status": status,
                "significance": action.get("significance") or "major",
                "gcal_event_id": None,
                "docket_id": docket_id,
                "source_entry_ids": prev_sources,
            }
        )

    # --- per-entry logic ---

    def _ensure_court(self, court_id: Optional[str]) -> None:
        """Cache court metadata (citation_string) on first sight."""
        if not court_id:
            return
        if self.store.get_court_citation(court_id) is not None:
            return
        try:
            c = self.cl.get_court(court_id)
        except Exception as e:
            # Surface the exception type alongside the message so an
            # operator can tell network / transport (httpx.* errors) from
            # API-side problems (CourtListener returning 4xx/5xx that
            # bubbles as HTTPStatusError) from parsing problems (JSON
            # decode errors). The court_id is the only fetch-identifying
            # piece worth logging; it doubles as the operator's pointer
            # back to the configured docket that needs investigation.
            log.warning(
                "court fetch failed id=%s: %s: %s",
                court_id,
                type(e).__name__,
                e,
            )
            return
        self.store.upsert_court(
            court_id,
            c.get("citation_string"),
            c.get("short_name"),
            c.get("full_name"),
        )

    def _handle_entry(
        self,
        case: CaseConfig,
        docket_id: int,
        court_id: str,
        tz: str,
        entry: dict[str, Any],
        stats: dict[str, int],
    ) -> bool:
        """True iff the entry made it through the regex filter and reached the LLM."""
        if not is_extractable(entry):
            log.debug("entry %s skipped by regex pre-filter", entry.get("id"))
            return False
        stats["entries_processed"] += 1

        pdf_texts = self._maybe_fetch_pdfs(entry)
        # Restrict known-events context to siblings in the same court.
        # Parallel proceedings in different venues must not feed each other's
        # context — a "stay appellate proceedings" order in court B would
        # otherwise contaminate court A's events with bogus CANCEL_HEARING actions.
        # Co-defendant dockets in the same court (multi-defendant criminal
        # cases) still aggregate correctly.
        known = self.store.get_hearings_in_court(case.case_id, court_id)
        referenced = self._resolve_docket_refs(docket_id, entry)
        known_deadlines = self.store.get_deadlines_in_court(case.case_id, court_id)

        # Multi-record collapse: when CourtListener split this logical PACER
        # docket across several docket_id rows (the pacer_case_id reconciler,
        # bug #7345), present them to the extractor AS ONE docket so the
        # cross-docket rule doesn't force a drift-suffixed key ("-2") for an
        # event that already exists under the sibling record's key. The
        # canonical id is min(group) — stable, unlike get_docket_group_ids's
        # date_modified ordering. Single-record dockets pass nothing (the
        # extractor's docket_id view is identity).
        group_docket_ids: Optional[set[int]] = None
        canonical_docket_id: Optional[int] = None
        meta = self.store.get_docket_meta(docket_id)
        docket_number = meta.get("docket_number") if meta else None
        if docket_number and court_id:
            group = self.store.get_docket_group_ids(docket_number, court_id)
            if len(group) > 1:
                group_docket_ids = set(group)
                canonical_docket_id = min(group)

        actions = llm.extract_actions(
            case_name=case.name,
            court_id=court_id,
            court_tz=tz,
            entry=entry,
            pdf_texts=pdf_texts,
            known_hearings=known,
            docket_id=docket_id,
            referenced_entries=referenced,
            known_deadlines=known_deadlines,
            group_docket_ids=group_docket_ids,
            canonical_docket_id=canonical_docket_id,
        )

        deadline_pass = _DeadlinePass()
        for action in actions:
            action = _normalize_action_category(action)
            atype = (action.get("type") or "").upper()
            stats["actions"] += 1
            if atype.endswith("_DEADLINE") or atype == "MARK_FILED":
                self._apply_deadline_action(
                    case, docket_id, tz, entry, action, deadline_pass
                )
            else:
                _validate_action_dial_in(action)
                self._apply_action(case, docket_id, tz, entry, action)

        return True

    def _resolve_docket_refs(
        self, docket_id: int, entry: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Look up entries that give the LLM context for the current entry.

        Combines two channels:

        1. *Explicit references* — when the entry text says "granting 65
           Motion" or "see [42]", we pull entry 65 / 42 by docket position.
        2. *Temporal proximity* — the most recent few hearing-relevant
           entries on the same docket. Many orders that schedule a hearing
           don't cite the underlying motion by docket number ("PAPERLESS
           Order Setting Telephonic Pretrial Conference..." with no "65"
           anywhere), so without this the LLM would title the hearing only
           from what the order says — losing details like "CIPA" that live
           in the originating motion just a few entries earlier.

        Misses (entries with no stored description, e.g. filter-failed
        notices) are silently skipped. Entries that appear in both channels
        are included once.
        """
        out: list[dict[str, Any]] = []
        seen_ids: set[int] = set()

        for n in _extract_docket_refs(entry):
            row = self.store.get_entry_by_number(docket_id, n)
            if row and (row.get("description") or row.get("short_description")):
                eid = row["entry_id"]
                seen_ids.add(eid)
                out.append({"entry_number": n, **row})

        recent = self.store.get_recent_relevant_entries(
            docket_id, entry.get("date_modified") or "", limit=5
        )
        for row in recent:
            eid = row["entry_id"]
            if eid not in seen_ids:
                seen_ids.add(eid)
                out.append({"entry_number": row.get("entry_number"), **row})

        return out

    def _maybe_fetch_pdfs(self, entry: dict[str, Any]) -> list[str]:
        """Pull PDF text for the LLM. Called only when an entry's fingerprint
        flips, i.e. on first sight or when CourtListener has changed something. PDFs are
        immutable once attached and we don't cache the extracted text — the
        rare fingerprint flip pays one extra round-trip."""
        if not _needs_pdf(entry):
            return []

        rds = entry.get("recap_documents") or []
        # Paperless / minute-entry placeholders: the entry has recap_document
        # rows but none of them point to anything fetchable.
        if rds and not any(_is_fetchable(rd) for rd in rds):
            log.debug(
                "entry %s has %d recap_document(s) but none are fetchable "
                "(paperless / not-yet-uploaded); skipping PDF stage",
                entry.get("id"),
                len(rds),
            )
            return []

        out: list[str] = []
        for rd in rds:
            doc_id = rd.get("id")
            if not doc_id:
                continue
            if not _is_fetchable(rd):
                # Single paperless doc inside an otherwise-fetchable entry —
                # skip it but don't bail on the entry as a whole.
                continue

            text = pdf.extract_text(rd)
            if text:
                out.append(text)
            elif not rd.get("is_available"):
                log.info(
                    "recap_doc %s not yet on PACER (entry %s); will retry next sync",
                    doc_id,
                    entry.get("id"),
                )
            else:
                log.info(
                    "recap_doc %s available but text extraction yielded "
                    "nothing; install pdftoppm + tesseract for OCR fallback",
                    doc_id,
                )
        return out

    def _apply_action(
        self,
        case: CaseConfig,
        docket_id: int,
        tz: str,
        entry: dict[str, Any],
        action: dict[str, Any],
    ) -> None:
        atype = (action.get("type") or "IGNORE").upper()
        if atype == "IGNORE":
            return

        key = action.get("hearing_key")
        if not key:
            log.warning("action without hearing_key: %s", action)
            return

        # ADD_HEARING requires a date. Date-less ADD_HEARINGs come from entries
        # that anticipate a hearing without scheduling it (motion-for-hearing,
        # plea agreement, etc.) — they create ghost rows that never get a
        # starts_at_utc and never appear on the calendar. Drop them; the actual
        # scheduling order will come through later as its own entry.
        if atype == "ADD_HEARING" and not action.get("local_date"):
            log.warning(
                "skipping date-less ADD_HEARING: case=%s key=%r entry=%s "
                "(LLM should have IGNOREd; treating as such)",
                case.case_id,
                key,
                entry["id"],
            )
            return

        log.info(
            "applying %s case=%s key=%r entry=%s date=%s time=%s",
            atype,
            case.case_id,
            key,
            entry["id"],
            action.get("local_date"),
            action.get("local_time"),
        )

        existing = self.store.get_hearing(case.case_id, key)
        cross = self._is_cross_court_mutation(existing, docket_id)
        if cross:
            log.warning(
                "rejecting cross-court hearing action: case=%s key=%r "
                "existing_court=%s current_court=%s entry=%s type=%s "
                "(LLM in current court reused a key already owned by another court)",
                case.case_id,
                key,
                cross[0],
                cross[1],
                entry["id"],
                atype,
            )
            return
        eid = entry["id"]
        prev_sources = list(existing.get("source_entry_ids", [])) if existing else []
        if eid not in prev_sources:
            prev_sources.append(eid)

        # docket_id is sticky after first ADD_HEARING — sibling-docket entries can
        # touch a hearing (CANCEL_HEARING, MARK_HELD, etc.) but the hearing's
        # canonical home docket (which feeds the description's case citation
        # and CourtListener link) shouldn't drift to whichever docket touched it last.
        sticky_docket_id = existing.get("docket_id") if existing else docket_id

        if atype == "CANCEL_HEARING":
            if existing:
                merged = dict(existing)
                merged.update(
                    status="cancelled",
                    notes=action.get("notes") or existing.get("notes"),
                    source_entry_ids=prev_sources,
                    docket_id=sticky_docket_id,
                )
                self.store.upsert_hearing(merged)
            elif action.get("local_date"):
                # Hearing was never in our store (its scheduling entry was
                # filtered out by the prefilter) but a memo endorsement is
                # adjourning it. Insert a fresh row directly into
                # 'cancelled' so the audit trail captures the event.
                self._insert_terminal_hearing(
                    case,
                    docket_id,
                    tz,
                    entry,
                    action,
                    status="cancelled",
                    prev_sources=prev_sources,
                )
            else:
                log.warning(
                    "CANCEL_HEARING on unknown key with no local_date: "
                    "case=%s key=%r entry=%s — dropping",
                    case.case_id,
                    key,
                    entry["id"],
                )
            return

        if atype == "MARK_HELD":
            if existing:
                # Date-proximity validation: if the action specifies a date
                # and it's > 2 days off from the existing hearing's date,
                # the LLM probably matched the wrong key. Reject so the
                # auto-held sweep can mark the real hearing later, and so
                # we don't poison the wrong row's source list.
                if not _mark_held_date_matches(action, existing):
                    log.warning(
                        "MARK_HELD date mismatch: case=%s key=%r "
                        "existing_starts=%s action_local_date=%s — rejecting",
                        case.case_id,
                        key,
                        existing.get("starts_at_utc"),
                        action.get("local_date"),
                    )
                    return
                merged = dict(existing)
                merged.update(
                    status="held",
                    source_entry_ids=prev_sources,
                    docket_id=sticky_docket_id,
                )
                # MARK_HELD normally preserves notes. But when the triggering
                # entry is the RECORD of the proceeding (a minute entry /
                # transcript / clerk's notes of proceedings held) and the
                # existing notes don't already describe the proceeding —
                # they're empty, or a pre-hearing administrative notice that
                # merely set the hearing up — adopt the record's account so the
                # calendar shows what happened, not the setup notice (the
                # anthropic-v-dow pi-motion-hearing regression, where the notes
                # were stuck on a clerk's Zoom-access notice). Prefer the LLM's
                # own notes when it wrote any; fall back to the record entry's
                # text, since the LLM routinely omits notes on a MARK_HELD for
                # an already-held row.
                new_notes = action.get("notes") or _proceeding_notes_from_entry(entry)
                if (
                    new_notes
                    and _entry_records_proceeding(entry)
                    and not _describes_proceeding(existing.get("notes"))
                ):
                    merged["notes"] = new_notes
                self.store.upsert_hearing(merged)
            elif action.get("local_date"):
                # Same as CANCEL_HEARING-on-unknown: a minute entry for a hearing
                # we never saw scheduled. Insert directly into 'held'.
                self._insert_terminal_hearing(
                    case,
                    docket_id,
                    tz,
                    entry,
                    action,
                    status="held",
                    prev_sources=prev_sources,
                )
            else:
                log.warning(
                    "MARK_HELD on unknown key with no local_date: "
                    "case=%s key=%r entry=%s — dropping",
                    case.case_id,
                    key,
                    entry["id"],
                )
            return

        # ADD_HEARING / RESCHEDULE_HEARING / UPDATE_DETAILS — figure out the new field set.
        local_date = action.get("local_date")
        local_time = action.get("local_time")

        starts_utc = existing.get("starts_at_utc") if existing else None
        if local_date:
            # Convert using the existing tz when one is set — a reschedule
            # via a sibling docket shouldn't move the wall-clock time.
            convert_tz = (existing.get("timezone") if existing else None) or tz
            starts_utc = _local_to_utc(local_date, local_time, convert_tz)

        # 0 from the LLM means "not specified" — same as null. Falling through
        # to the default keeps zero-length blips out of subscribers' calendars.
        # We also treat an EXISTING duration of 0 as "unknown" so a follow-up
        # UPDATE_DETAILS can repair a hearing that was first inserted by an
        # entry that didn't know the duration (e.g. an ADD_HEARING whose entry didn't
        # specify length, then a later UPDATE_DETAILS that also doesn't —
        # without this, the row stays pinned at 0 forever). For date-only
        # all-day events, _default_duration with time_set=False returns 0,
        # so we still land on 0 in that case — no regression.
        duration = action.get("duration_minutes") or None
        if duration is None and existing and atype != "RESCHEDULE_HEARING":
            duration = existing.get("duration_minutes") or None
        if duration is None:
            duration = _default_duration(action.get("hearing_type"), bool(local_time))

        # Timezone is sticky after first insertion. A hearing happens in one
        # courthouse; later entries from sibling dockets in different
        # timezones (e.g. an N.D. Cal entry referencing a D.C. Cir oral
        # argument) shouldn't shift the displayed tz, especially since the
        # stored UTC was computed from the original docket's tz.
        sticky_tz = existing.get("timezone") if existing else tz

        # Significance: stickier than other fields because the LLM rarely sets
        # it on UPDATE_DETAILS / RESCHEDULE_HEARING. If the new action has it, prefer
        # that; otherwise keep what we already had.
        significance = action.get("significance") or (
            existing.get("significance") if existing else None
        )

        merged: dict[str, Any] = {
            "case_id": case.case_id,
            "hearing_key": key,
            "title": action.get("title")
            or (
                existing.get("title")
                if existing
                else self._hearing_fallback_title(case.case_id, key)
            ),
            "starts_at_utc": starts_utc,
            "duration_minutes": duration,
            "timezone": sticky_tz,
            "location": action.get("location")
            or (existing.get("location") if existing else None),
            "judge": action.get("judge")
            or (existing.get("judge") if existing else None),
            "notes": action.get("notes")
            or (existing.get("notes") if existing else None),
            "dial_in": action.get("dial_in")
            or (existing.get("dial_in") if existing else None),
            "status": "scheduled",
            "significance": significance,
            "gcal_event_id": existing.get("gcal_event_id") if existing else None,
            "docket_id": sticky_docket_id,
            "source_entry_ids": prev_sources,
        }
        self.store.upsert_hearing(merged)

    # --- deadlines ---

    def _superseded_by(
        self,
        deadline_pass: _DeadlinePass,
        key: str,
        existing: Optional[dict[str, Any]],
        docket_id: int,
        entry: dict[str, Any],
    ) -> Optional[int]:
        """The id of a source entry that supersedes this re-read of
        ``entry`` on deadline ``key``, or None when the action may apply.

        A re-read is an entry already in the row's ``source_entry_ids``
        (its text changed, so it is processed again). It is superseded when
        another source entry of the row was filed later (``_filed_later``:
        by ``date_filed``, then entry number on the same PACER docket); the
        latest such entry is returned. The order of ``source_entry_ids`` is
        not used: it is the order entries were first processed, which a
        backfill (entries arrive by last-modified time), a multi-docket
        case (one docket at a time), or a duplicate-row merge does not keep
        in filing order. A new entry is never superseded, and neither is a
        re-read when no other source entry is known to be later.

        Decided once per key per ``process_entry`` call, on the first
        action, and remembered in ``deadline_pass``.
        """
        if key in deadline_pass.superseded_by:
            return deadline_pass.superseded_by[key]
        eid = entry["id"]
        sources = list(existing.get("source_entry_ids") or []) if existing else []
        reread = eid in sources
        deadline_pass.reread[key] = reread
        latest: Optional[int] = None
        if reread:
            meta = self.store.get_docket_meta(docket_id) or {}
            current = EntryFilingOrder(
                docket_id=docket_id,
                entry_number=entry.get("entry_number"),
                date_filed=entry.get("date_filed"),
                docket_number=meta.get("docket_number"),
                court_id=meta.get("court_id"),
            )
            others = [
                s
                for s in sources
                if s != eid and isinstance(s, int) and not isinstance(s, bool)
            ]
            later = [
                (order, sid)
                for sid, order in self.store.get_entry_filing_order(others).items()
                if _filed_later(order, current)
            ]
            if later:
                latest = max(
                    later,
                    key=lambda p: (p[0]["date_filed"] or "", p[0]["entry_number"] or 0),
                )[1]
        deadline_pass.superseded_by[key] = latest
        return latest

    @staticmethod
    def _log_held_reread(
        case: CaseConfig,
        key: str,
        entry_id: Any,
        latest: int,
        atype: str,
        outcome: str,
    ) -> None:
        """The one INFO line a superseded re-read logs."""
        log.info(
            "holding back superseded re-read: case=%s key=%r entry=%s type=%s "
            "latest_source_entry=%s — %s",
            case.case_id,
            key,
            entry_id,
            atype,
            latest,
            outcome,
        )

    def _apply_deadline_action(
        self,
        case: CaseConfig,
        docket_id: int,
        tz: str,
        entry: dict[str, Any],
        action: dict[str, Any],
        deadline_pass: _DeadlinePass,
    ) -> None:
        atype = (action.get("type") or "").upper()
        key = action.get("deadline_key")
        if not key:
            log.warning("deadline action without deadline_key: %s", action)
            return

        # ADD_DEADLINE with no date is allowed ONLY when the LLM explicitly
        # marks it conditional (deadline runs from an unknown future event,
        # e.g. "21 days after resolution of [related case]"). The row is
        # persisted with due_at_utc=NULL so the renderers skip it (no fake
        # calendar entry) while the summary scaffold still surfaces the
        # verbatim court text from `notes`. A date-less ADD_DEADLINE without
        # the conditional flag is a motion-anticipating-a-deadline that the
        # LLM should have IGNOREd — drop it.
        if atype == "ADD_DEADLINE" and not action.get("local_date"):
            if not action.get("conditional"):
                log.warning(
                    "skipping date-less ADD_DEADLINE: case=%s key=%r entry=%s "
                    "(LLM should have IGNOREd or marked conditional)",
                    case.case_id,
                    key,
                    entry["id"],
                )
                return
            log.info(
                "applying conditional ADD_DEADLINE: case=%s key=%r entry=%s notes=%r",
                case.case_id,
                key,
                entry["id"],
                (action.get("notes") or "")[:120],
            )

        if atype in (
            "ADD_DEADLINE",
            "RESCHEDULE_DEADLINE",
        ) and _is_speedy_trial_exclusion_end(entry, action):
            log.warning(
                "skipping %s: case=%s key=%r entry=%s date=%s is the end of a "
                "Speedy Trial Act excluded period, not a deadline",
                atype,
                case.case_id,
                key,
                entry["id"],
                action.get("local_date"),
            )
            return

        log.info(
            "applying %s case=%s key=%r entry=%s date=%s",
            atype,
            case.case_id,
            key,
            entry["id"],
            action.get("local_date"),
        )

        existing = self.store.get_deadline(case.case_id, key)
        cross = self._is_cross_court_mutation(existing, docket_id)
        if cross:
            log.warning(
                "rejecting cross-court deadline action: case=%s key=%r "
                "existing_court=%s current_court=%s entry=%s type=%s "
                "(LLM in current court reused a key already owned by another court)",
                case.case_id,
                key,
                cross[0],
                cross[1],
                entry["id"],
                atype,
            )
            return
        eid = entry["id"]
        prev_sources = list(existing.get("source_entry_ids", [])) if existing else []
        if eid not in prev_sources:
            prev_sources.append(eid)
        sticky_docket_id = existing.get("docket_id") if existing else docket_id
        sticky_tz = existing.get("timezone") if existing else tz

        # Superseded re-read: this entry was already a source of the row, and
        # another source entry was filed after it, so the later entry's date
        # and status stand. CANCEL / MARK_FILED are dropped here; ADD /
        # RESCHEDULE go on, keep the date and status, and may refresh the
        # descriptive fields further down.
        superseded_by = self._superseded_by(
            deadline_pass, key, existing, docket_id, entry
        )
        if superseded_by is not None and atype in ("CANCEL_DEADLINE", "MARK_FILED"):
            self._log_held_reread(case, key, eid, superseded_by, atype, "no change")
            return

        if atype == "CANCEL_DEADLINE":
            deadline_pass.cancelled.add(key)
            if existing:
                merged = dict(existing)
                merged.update(
                    status="cancelled",
                    notes=action.get("notes") or existing.get("notes"),
                    source_entry_ids=prev_sources,
                    docket_id=sticky_docket_id,
                )
                self.store.upsert_deadline(merged)
            elif action.get("local_date"):
                # Same fallback as hearings: insert a fresh row directly into
                # 'cancelled' so the audit trail captures the vacatur.
                due_at_utc = _deadline_local_to_utc(
                    action["local_date"], action.get("local_time"), tz
                )
                self.store.upsert_deadline(
                    {
                        "case_id": case.case_id,
                        "deadline_key": key,
                        "title": action.get("title") or _fallback_deadline_title(key),
                        "due_at_utc": due_at_utc,
                        "timezone": tz,
                        "notes": action.get("notes"),
                        "status": "cancelled",
                        "significance": action.get("significance") or "major",
                        "deadline_type": action.get("deadline_type"),
                        "docket_id": docket_id,
                        "source_entry_ids": prev_sources,
                    }
                )
            else:
                log.warning(
                    "CANCEL_DEADLINE on unknown key with no local_date: "
                    "case=%s key=%r entry=%s — dropping",
                    case.case_id,
                    key,
                    entry["id"],
                )
            return

        if atype == "MARK_FILED":
            if existing:
                merged = dict(existing)
                merged.update(
                    status="met",
                    source_entry_ids=prev_sources,
                    docket_id=sticky_docket_id,
                )
                self.store.upsert_deadline(merged)
            else:
                log.info(
                    "MARK_FILED on unknown key (no row to update): "
                    "case=%s key=%r entry=%s",
                    case.case_id,
                    key,
                    entry["id"],
                )
            return

        # ADD_DEADLINE / RESCHEDULE_DEADLINE
        # Convert via the existing row's tz (sticky) so a sibling-docket
        # extension doesn't shift the deadline's wall-clock by tz.
        convert_tz = (existing.get("timezone") if existing else None) or tz
        due_at_utc = existing.get("due_at_utc") if existing else None
        if action.get("local_date"):
            due_at_utc = _deadline_local_to_utc(
                action["local_date"], action.get("local_time"), convert_tz
            )
        elif atype == "ADD_DEADLINE" and action.get("conditional"):
            # Explicitly conditional — clear any prior date so the renderer
            # skips this row and the summary scaffold surfaces the verbatim
            # court text in `notes` instead of an estimated date.
            due_at_utc = None
        significance = action.get("significance") or (
            existing.get("significance") if existing else None
        )
        if existing is not None and superseded_by is not None:
            # A superseded re-read never moves the date or the status. When
            # it states the row's current day its text cannot contradict the
            # row, so it may refresh the descriptive fields (a PDF that has
            # since become available is the usual reason for the re-read);
            # on any other day its notes would describe a date the later
            # entry replaced, so nothing is written.
            if _same_due_day(existing.get("due_at_utc"), due_at_utc, convert_tz):
                refreshed = dict(existing)
                refreshed.update(
                    title=action.get("title") or existing.get("title"),
                    notes=action.get("notes") or existing.get("notes"),
                    significance=significance,
                    deadline_type=action.get("deadline_type")
                    or existing.get("deadline_type"),
                )
                self.store.upsert_deadline(refreshed)
                outcome = "descriptive fields refreshed, date and status kept"
            else:
                outcome = "no change (it states a different day)"
            self._log_held_reread(case, key, eid, superseded_by, atype, outcome)
            return
        # The status the row takes (see _status_after_readd): restating the
        # same day keeps met and (at the exact same time) passed. Cancelled
        # is kept only on a re-read of an entry that did not itself cancel
        # the row earlier in this read; a new entry re-setting the deadline,
        # or one that cancels and re-sets it, revives it.
        status = "pending"
        if existing is not None:
            status = _status_after_readd(
                existing,
                due_at_utc,
                convert_tz,
                keep_cancelled=deadline_pass.reread[key]
                and key not in deadline_pass.cancelled,
            )
            if status != "pending":
                log.info(
                    "keeping deadline status %r on re-add: case=%s key=%r entry=%s",
                    status,
                    case.case_id,
                    key,
                    eid,
                )
        merged: dict[str, Any] = {
            "case_id": case.case_id,
            "deadline_key": key,
            "title": action.get("title")
            or (existing.get("title") if existing else _fallback_deadline_title(key)),
            "due_at_utc": due_at_utc,
            "timezone": sticky_tz,
            "notes": action.get("notes")
            or (existing.get("notes") if existing else None),
            "status": status,
            "significance": significance,
            "deadline_type": action.get("deadline_type")
            or (existing.get("deadline_type") if existing else None),
            "gcal_event_id": existing.get("gcal_event_id") if existing else None,
            "docket_id": sticky_docket_id,
            "source_entry_ids": prev_sources,
        }
        self.store.upsert_deadline(merged)
