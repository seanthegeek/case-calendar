"""One-time backfill of deadlines.filed_entry_ids for rows that predate it.

Deadlines met before the filed_entry_ids column existed have no recorded
filing. This module guesses one — the row's last source entry, which the
extractor appended when it marked the row filed — and accepts the guess only
when the heuristics below hold: the entry names a filer the rule can resolve,
isn't court-issued, is an amicus filing only for an amicus deadline, comes
from the party the deadline calls on (judged against the docket caption),
and passes the date check. Every one of the 65 met rows in the
maintainer's store was read against these rules (agent-docs/DESIGN-DECISIONS.md,
the filing-deadlines note); other stores get the same rules unaudited.

The answer is frozen once, at upgrade. A row rejected then — say because its
source entry was still a stub with no description — stays rejected even if
the entry is filled in later; it gets a filing only if a later MARK_FILED
records one.

It runs ONCE, from Store._migrate, and writes its answer into the
column: the accepted guess plus the due date it met, or []. Nothing
reads these heuristics at summary time — after the backfill every row holds
either [] or a recorded list, and a later MARK_FILED can't move a guess
(it used to: a guess read from "the last source entry" at read time followed
whatever entry was appended next). The heuristics are not a general test of
who filed an entry; on other descriptions they are wrong in both directions,
which is why new rows rely on the recording model's party_filing
judgment instead.

Imported lazily by Store._migrate (only when some row still has NULL),
so the store doesn't import the summary pipeline at module load.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any, Optional

from .deadline_dates import filing_timing
from .summary import _entry_description_head

if TYPE_CHECKING:
    from .store import Store

log = logging.getLogger(__name__)


# Leading clutter a docket clerk puts before the real entry head: a
# bracketed "[VACATED PURSUANT TO ORDER ...] --" note, "ENTERED IN
# ERROR.....", "**LOCKED PER FILER REQUEST**", stray punctuation.
_ENTRY_HEAD_CLUTTER_RE = re.compile(
    r"^(?:\[[^\]]*\]|entered\s+in\s+error\b|locked\s+per\s+filer\s+request\b|[\W_]+)+",
    re.IGNORECASE,
)
# An entry the COURT issued (an order, minute entry, judgment, opinion,
# clerk's notes) rather than a party's filing, read from the entry's head.
# Verbatim heads it must match: "CLERK'S ORDER [2198350] filed directing
# ..." and "PER CURIAM ORDER [2199814] filed ..." (D.C. Cir. 26-1049),
# "Minute Order for proceedings held before Magistrate Judge ..." (S.D. Fla.
# us-v-ashtor), "ORDER TO CONTINUE - Ends of Justice ..." (us-v-knoot),
# "Minute Entry for proceedings held before Judge ..." (us-v-wei). It is
# anchored at the head, so a party's "In Limine MOTION for Order ..." or
# "Opposition to Motion ..." does not match.
_COURT_ISSUED_HEAD_RE = re.compile(
    r"(?:minute\s+(?:entry|order)"
    r"|(?:electronic\s+)?clerk['’]?s\s+(?:notes|order|judgment)"
    r"|(?:(?:per\s+curiam|paperless|text|endorsed|memorandum|amended|"
    r"scheduling|sealed)\s+)*(?:order|judgment|opinion|mandate))\b",
    re.IGNORECASE,
)


def _is_court_issued(entry: dict[str, Any]) -> bool:
    """True when ``entry`` reads as court-issued (an order, minute entry,
    judgment, opinion, clerk's notes) rather than a party's filing."""
    head = (entry.get("description") or "").strip() or _entry_description_head(entry)
    head = _ENTRY_HEAD_CLUTTER_RE.sub("", head)
    return bool(_COURT_ISSUED_HEAD_RE.match(head))


def _legacy_filing_candidate(deadline: dict[str, Any]) -> Optional[int]:
    """The entry id a row that PREDATES the ``filed_entry_ids`` column (NULL
    — only rows written before the column existed; every newer row starts at
    ``[]``) most likely met it by: its LAST source entry, which the
    extractor appended when it marked the row filed. Only a row with at
    least two source entries qualifies — a lone source is the entry that
    created the row, which cannot also be the filing that met it. The caller
    still applies the resolvable-filer, party, and date checks
    (:func:`_names_party_filer`, :func:`_legacy_filer_matches`,
    :func:`deadline_dates.filing_timing`)."""
    sources = deadline.get("source_entry_ids") or []
    if len(sources) < 2:
        return None
    return sources[-1]  # an int: Store._row_to_deadline keeps only int ids


# --- Who filed it: the party check for rows with nothing recorded ---------
#
# The one-time backfill guesses the filing from the row's last source entry, so
# for those rows ONLY the guess must also come from the party the deadline
# calls on. Without this check the store's 65 met rows on 2026-11-29 gave
# three wrong pairings: an amici curiae brief for anthropic-v-dow's
# defendants-opposition-cross-msj, Sohaib Akhter's objections for us-v-akhter's
# govt-jury-instructions-briefing, and a clerk's "Rule 5(c)(3) Documents
# Received" for us-v-zheng-et-al's govt-indictment-deadline-zheng. The rule
# is one comparison of two parties, each resolved to a side of the docket's
# caption ("A v. B"); when either party can't be told, nothing is accepted.

# Party words, each mapped to one role.
_PARTY_ROLE_WORDS = {
    "govt": "gov",
    "government": "gov",
    "gov": "gov",
    "usa": "gov",
    "prosecution": "gov",
    "defense": "defendant",
    "defence": "defendant",
    "defendant": "defendant",
    "defendants": "defendant",
    "deft": "defendant",
    "plaintiff": "plaintiff",
    "plaintiffs": "plaintiff",
    "petitioner": "petitioner",
    "petitioners": "petitioner",
    "respondent": "respondent",
    "respondents": "respondent",
    "appellant": "appellant",
    "appellants": "appellant",
    "appellee": "appellee",
    "appellees": "appellee",
    "joint": "joint",
    "parties": "joint",
    "amicus": "amicus",
    "amici": "amicus",
}
# Which caption side a role sits on: the first-named party in "A v. B" is the
# plaintiff / petitioner. Appellant and appellee follow no fixed caption
# order, so they only ever match the same word on the filing.
_ROLE_SIDE = {"plaintiff": "A", "petitioner": "A", "defendant": "B", "respondent": "B"}
# Words that name the federal government as a party ("USA", "United States
# Department of War", "Federal Housing Finance Agency", "Executive Office of
# the President").
_GOV_PARTY_RE = re.compile(
    r"\bUnited\s+States\b|\bU\.\s?S\.|\bUSA\b|\bGovernment\b|\bDepartment\s+of\b"
    r"|\bFederal\b(?!\s+(?:Public|Community)\s+Defenders?\b)|\bExecutive\s+Office\b",
    re.IGNORECASE,
)
# Caption words too generic to tell the two sides apart.
_CAPTION_STOPWORDS = {
    "united",
    "states",
    "america",
    "department",
    "government",
    "federal",
    "inc",
    "corp",
    "corporation",
    "company",
    "ltd",
    "llc",
    "pbc",
    "the",
    "and",
    "et",
    "al",
    "people",
    "state",
    "office",
}
# Where the filer's name in a docket description ends: the subject ("as to"),
# the motion it answers ("re", or a docket number like "449"), the docket it
# was filed in ("in 26-1049"), a nested "filed by", a bracket, or a sentence
# end (a period after a lowercase word, so "Paul S.
# Atkins" and "Jr." don't end it).
_FILER_END_RE = re.compile(
    r"\s+as\s+to\b|\s+re\s|\s+in\s|\s+\d|\s+filed\b|[(\[;]"
    r"|(?<=[a-z]{2})\.(?:\s|$)",
    re.IGNORECASE,
)
_FILED_BY_RE = re.compile(r"\bfiled\s*by\s*", re.IGNORECASE)
_BY_RE = re.compile(r"\bby\s+", re.IGNORECASE)
_JOINT_FILING_RE = re.compile(r"\bjoint\b|\bstipulat", re.IGNORECASE)
_AMICUS_RE = re.compile(r"\bamic(?:us|i)\b", re.IGNORECASE)
_TITLE_POSSESSOR_RE = re.compile(
    r"^\s*([\w .,&-]{1,60}?)(?:['’]s|s['’])\s", re.IGNORECASE
)


def _name_tokens(text: str) -> set[str]:
    return {
        w
        for w in re.findall(r"[a-z]+", (text or "").lower())
        if len(w) >= 4 and w not in _CAPTION_STOPWORDS
    }


def _caption_sides(caption: Optional[str]) -> Optional[dict[str, Any]]:
    """Split a docket caption "A v. B" into its two sides: each side's
    distinctive name words, plus which side (if exactly one) is the federal
    government. None when the caption has no " v. "."""
    parts = re.split(r"\s+v\.?\s+", caption or "", maxsplit=1)
    if len(parts) != 2:
        return None
    a, b = parts
    gov = [side for side, text in (("A", a), ("B", b)) if _GOV_PARTY_RE.search(text)]
    return {
        "A": _name_tokens(a),
        "B": _name_tokens(b),
        "gov": gov[0] if len(gov) == 1 else None,
    }


def _side_from_names(text: str, sides: dict[str, Any]) -> Optional[str]:
    words = _name_tokens(text)
    hits = [side for side in ("A", "B") if words & sides[side]]
    return hits[0] if len(hits) == 1 else None


def _role_side(role: Optional[str], sides: dict[str, Any]) -> Optional[str]:
    if role == "gov":
        return sides["gov"]
    return _ROLE_SIDE.get(role or "")


def _deadline_party(
    deadline: dict[str, Any], sides: dict[str, Any]
) -> tuple[Optional[str], Optional[str]]:
    """``(role, side)`` of the party a deadline calls on, or ``(None, None)``.

    Read from the key's LEADING word — the extraction prompt builds a
    deadline_key as "who files what" ("govt-response-...",
    "respondents-response-...", "anthropic-msj") — else from a possessive at
    the start of the title ("Government's brief ...", "Anthropic's Reply").
    A name later in the key ("sentencing-memo-martino") names whom the filing
    concerns, not who files it, so it is not read.
    """
    lead = (deadline.get("deadline_key") or "").split("-", 1)[0].lower()
    candidates = [lead]
    m = _TITLE_POSSESSOR_RE.match(deadline.get("title") or "")
    if m:
        candidates.append(m.group(1))
    for text in candidates:
        role = _PARTY_ROLE_WORDS.get(text.strip().lower())
        if role:
            return role, _role_side(role, sides)
        side = _side_from_names(text, sides)
        if side:
            return None, side
    return None, None


def _filer_party(
    entry: dict[str, Any], sides: dict[str, Any]
) -> tuple[Optional[str], Optional[str]]:
    """``(role, side)`` of whoever filed ``entry``, read from the "filed by
    ..." / "by ..." part of its description; ``(None, None)`` when the
    description names no filer or the name fits neither caption side."""
    head = (entry.get("description") or "").strip()
    head = _ENTRY_HEAD_CLUTTER_RE.sub("", head)
    if _names_amicus_as_filer(head):
        return "amicus", None
    # The EARLIEST "by": in "RESPONSE by Linwei Ding 449 Sentencing
    # Memorandum filed by USA" the filer is Linwei Ding; the later "filed by
    # USA" belongs to the memorandum being answered.
    found_by = [m for m in (_FILED_BY_RE.search(head), _BY_RE.search(head)) if m]
    if not found_by:
        return None, None
    m = min(found_by, key=lambda x: x.start())
    filer = head[m.end() :]
    end = _FILER_END_RE.search(filer)
    if end:
        filer = filer[: end.start()]
    first = (re.findall(r"[a-z]+", filer.lower()) or [""])[0]
    role = _PARTY_ROLE_WORDS.get(first)
    # Every signal is read, and any disagreement makes the filer unknown —
    # "Statement by Linwei Ding of Non-Opposition to the United States'
    # Motion" (us-v-ding entry 443139104) names both a defendant and the
    # government, as does a joint "USA, <defendant>" filing.
    by_role = _role_side(role, sides) if role != "gov" else None
    by_gov = sides["gov"] if _GOV_PARTY_RE.search(filer) else None
    by_name = _side_from_names(filer, sides)
    if role == "gov" and not by_gov:
        return None, None  # "by USA" on a caption with no government side
    # Government WORDS (not a leading role word like "by USA" / "by
    # Plaintiff United States") can't be trusted when the other side has no
    # name words to check them against: "Objection by Jinchao Wei to
    # Government's Proposed Jury Instructions" on "United States v. Wei"
    # (a 3-letter surname leaves side B's name set empty) would otherwise
    # read as the government. The conflict can't be seen, so it's unknown.
    if by_gov and role != "gov" and by_role is None:
        other = "B" if by_gov == "A" else "A"
        if not sides[other]:
            return None, None
    found = {s for s in (by_role, by_gov, by_name) if s}
    if len(found) > 1:
        return None, None
    side = found.pop() if found else None
    if role is None and by_gov:
        role = "gov"
    return role, side


def _names_party_filer(entry: dict[str, Any], caption: Optional[str]) -> bool:
    """True when the entry's "by" / "filed by" clause names a filer that
    :func:`_filer_party` resolves to a role or a caption side. Part of the
    audited heuristic for GUESSED filings on rows that predate the
    ``filed_entry_ids`` column only — it is not a general test of who filed
    an entry (court entries can mention a party "by" clause, and real party
    filings can name a filer it can't resolve)."""
    sides = _caption_sides(caption)
    if sides is None:
        return False
    role, side = _filer_party(entry, sides)
    return role is not None or side is not None


def _is_amicus_filing(entry: dict[str, Any]) -> bool:
    head = _ENTRY_HEAD_CLUTTER_RE.sub("", (entry.get("description") or "").strip())
    return _names_amicus_as_filer(head)


# Where an entry's own document title ends: what it responds to, supports,
# or who filed it. "Brief of Amici Curiae ... in Support of Plaintiff's
# Motion" is an amicus brief; "RESPONSE ... to Amici Curiae brief" is not.
_DOC_TITLE_END_RE = re.compile(
    r"\s(?:to|re|in\s+support|in\s+opposition|filed|by)\b|\bfiled\s*by", re.IGNORECASE
)


def _names_amicus_as_filer(head: str) -> bool:
    """True when the entry's own document title, or its filer, is an amicus
    — not when it merely answers or mentions an amicus brief."""
    end = _DOC_TITLE_END_RE.search(head)
    title = head[: end.start()] if end else head
    if _AMICUS_RE.search(title):
        return True
    found_by = [m for m in (_FILED_BY_RE.search(head), _BY_RE.search(head)) if m]
    if not found_by:
        return False
    m = min(found_by, key=lambda x: x.start())
    filer = head[m.end() :]
    filer = re.split(r"\s+to\s", filer, maxsplit=1)[0]
    stop = _FILER_END_RE.search(filer)
    return bool(_AMICUS_RE.search(filer[: stop.start()] if stop else filer))


def _is_amicus_deadline(deadline: dict[str, Any]) -> bool:
    text = f"{deadline.get('deadline_key') or ''} {deadline.get('title') or ''}"
    return bool(_AMICUS_RE.search(text.replace("-", " ")))


def _caption_for(
    store: Store, deadline: dict[str, Any], entry: dict[str, Any]
) -> Optional[str]:
    """The caption of the deadline's docket (else the filing's docket)."""
    for did in (deadline.get("docket_id"), entry.get("docket_id")):
        if did is not None:
            name = (store.get_docket_meta(did) or {}).get("case_name")
            if name:
                return name
    return None


def _legacy_filer_matches(
    deadline: dict[str, Any], entry: dict[str, Any], caption: Optional[str]
) -> bool:
    """True when the guessed filing came from the party the deadline calls on.

    Both parties resolve to a role and/or a side of the caption; they match
    when the roles are the same word (an "Appellant" filing for an
    "appellant-..." deadline) or they sit on the same side (a filing "by USA"
    for a "govt-..." deadline on "United States v. Akhter"; "filed by Peter
    B. Hegseth and United States Department of War" for "respondents-..." on
    "Anthropic PBC v. United States Department of War"). A joint deadline
    needs a filing that calls itself joint or a stipulation. An amicus filing
    only meets an amicus deadline. Anything undetermined fails.
    """
    sides = _caption_sides(caption)
    if sides is None:
        return False
    want_role, want_side = _deadline_party(deadline, sides)
    got_role, got_side = _filer_party(entry, sides)
    if want_role == "joint":
        head = _ENTRY_HEAD_CLUTTER_RE.sub("", (entry.get("description") or ""))
        return got_role != "amicus" and bool(_JOINT_FILING_RE.search(head[:120]))
    if "amicus" in (want_role, got_role):
        return want_role == got_role == "amicus"
    if want_role and want_role == got_role:
        return True
    return want_side is not None and want_side == got_side


def _legacy_guess_accepted(
    deadline: dict[str, Any], entry: dict[str, Any], caption: Optional[str]
) -> bool:
    """The audited heuristics for a GUESSED filing (rows that predate the
    ``filed_entry_ids`` column only): it names a filer the rule can resolve, isn't
    court-issued, is an amicus brief only for an amicus deadline, and comes
    from the party the deadline calls on."""
    return (
        _names_party_filer(entry, caption)
        and not _is_court_issued(entry)
        and not (_is_amicus_filing(entry) and not _is_amicus_deadline(deadline))
        and _legacy_filer_matches(deadline, entry, caption)
    )


def guess_filing(store: "Store", deadline: dict[str, Any]) -> Optional[int]:
    """The entry the heuristics credit a met, pre-column row with, or None.

    Looks the guess up only on the deadline docket's group (like the summary
    does), and applies the same "before the deadline was set" date check:
    a filing dated before the row's first source entry doesn't count.
    """
    if (
        deadline.get("status") != "met"
        or (deadline.get("significance") or "") == "minor"
    ):
        return None
    cand = _legacy_filing_candidate(deadline)
    if cand is None:
        return None
    meta = store.get_docket_meta(deadline.get("docket_id") or 0) or {}
    number, court = meta.get("docket_number"), meta.get("court_id")
    group = (store.get_docket_group_ids(number, court) if number and court else []) or [
        d for d in (deadline.get("docket_id"),) if d is not None
    ]
    # source_entry_ids comes from Store._row_to_deadline: positive integer
    # ids only, and at least two of them (the candidate check above).
    sources = deadline.get("source_entry_ids") or []
    first_id: int = sources[0]
    lookup = [cand, first_id]
    by_id = {e["id"]: e for e in store.get_entries_with_documents_by_ids(group, lookup)}
    entry = by_id.get(cand)
    if entry is None:
        return None
    first = by_id.get(first_id) if first_id != cand else None
    set_on = ((first or {}).get("date_filed") or "")[:10] or None
    if not _legacy_guess_accepted(
        deadline, entry, _caption_for(store, deadline, entry)
    ):
        return None
    if filing_timing(deadline, entry, set_on) is None:
        return None
    return cand


def backfill_filed_entry_ids(store: "Store") -> int:
    """Give every row with NULL filed_entry_ids its one-time answer.

    A met, non-minor row whose guess is accepted gets [guess] and
    filed_for_due_at_utc = its current due date; every other row gets
    []. Values the guess can't use give [] — some are simply read as
    nothing usable (a deeply nested ``source_entry_ids`` decodes to no ids;
    an integer due date reads as no date), and when reading a row raises
    (a text ``docket_id``, a BLOB title or description, …) the row gets []
    and a WARNING names it: the backfill runs inside ``Store._migrate`` on
    every open, so one bad row would otherwise stop every command. That
    includes errors SQLite itself raises while reading the row (text it
    can't decode as UTF-8 raises OperationalError), so read errors are not
    split out by class. A failure outside the per-row read — the UPDATE
    that writes the answer, or the commit in ``Store._open`` — still
    aborts the whole migration, which is rolled back and retried on the next
    open. Idempotent:
    only NULL rows are touched (the UPDATE re-checks, so a row another
    process already filled in is left alone), and none remain after.
    Writes with a direct UPDATE in the caller's transaction, with no stale
    flag. Against a store that ran this branch's earlier builds, the
    summary reads the same filing it already did; against a store from
    before the column, credited rows DO change what the summary can say —
    run ``case-calendar summarize --force`` after upgrading (the CHANGELOG
    says so). Returns the number of rows given a filing.
    """
    from .store import Store

    # Read only the rowids up front: an integer column SQLite can always
    # return. Each row's other columns are read inside its own try, so a
    # value SQLite can't even decode (invalid UTF-8 in a TEXT column raises
    # OperationalError on fetch) fails that row alone.
    rowids = [
        r[0]
        for r in store.conn.execute(
            "SELECT rowid FROM deadlines WHERE filed_entry_ids IS NULL"
        ).fetchall()
    ]
    credited = emptied = gone = 0
    for rowid in rowids:
        due_for: Optional[str] = None
        label = f"rowid={rowid}"
        try:
            row = store.conn.execute(
                "SELECT * FROM deadlines WHERE rowid=?", (rowid,)
            ).fetchone()
            if row is None:
                # Deleted by another process since the rowid read: there is
                # nothing to back-fill, and it is not a read failure.
                gone += 1
                continue
            label = f"case={row['case_id']} key={row['deadline_key']!r}"
            d = Store._row_to_deadline(row)
            eid = guess_filing(store, d)
            if eid is not None:
                due_for = d.get("due_at_utc")
        # Deliberately broad: one row's bad data must never stop the store
        # from opening for every command, and every failure while READING a
        # row is treated the same way — the row gets [] and a WARNING. Read
        # errors are not split out by exception class: listing failure
        # shapes lost three times (RecursionError, OverflowError, ValueError,
        # TypeError from different hand-edited columns), and SQLite itself
        # raises OperationalError for text it can't decode, so even "a
        # database error means the environment" was wrong. Leaving a row NULL
        # to retry later is not an option either: a NULL row would be
        # guessed later from a source list that may have moved since —
        # exactly what freezing the guess prevents. A real environment
        # failure still aborts the whole migration, because the UPDATE below
        # and Store._open's commit sit outside this catch.
        except Exception as exc:  # noqa: BLE001 — see the comment above
            log.warning(
                "filed_entry_ids backfill: can't read deadline %s (%s: %s); "
                "recording no filing for it",
                label,
                type(exc).__name__,
                str(exc)[:200],
            )
            eid = None
        cur = store.conn.execute(
            "UPDATE deadlines SET filed_entry_ids=?, filed_for_due_at_utc=? "
            "WHERE rowid=? AND filed_entry_ids IS NULL",
            (json.dumps([eid] if eid is not None else []), due_for, rowid),
        )
        if cur.rowcount == 1:
            if eid is not None:
                credited += 1
            else:
                emptied += 1
    if rowids:
        log.info(
            "filed_entry_ids backfill: %d deadline row(s) had no value; %d given "
            "the filing the audited heuristics credit, %d set to [], %d already "
            "filled in by another process, %d deleted by another process",
            len(rowids),
            credited,
            emptied,
            len(rowids) - credited - emptied - gone,
            gone,
        )
    return credited
