"""`on_unresolved: DROP_FAILED` (decision-log 2026-11-28): a unit the agent could not get through the gates
is settled by rule instead of a human review task. Deterministic, no model knowledge:

- the last draft is cut down to the largest prefix-greedy subset of its records (mentions, then links,
  descriptions, claims, each in draft order) that passes every deterministic gate (`canonicalize`,
  assertion rules, table row/qualifier checks); a record depending on a dropped one is dropped with it;
- a kept record must also carry a valid SUPPORTED verdict of a support check of that draft (verdict with
  evidence that resolves in the unit; for a mention, evidence covering its occurrence). Records without
  one are excluded and the cut is redone, until every kept record is supported;
- nothing left = EMPTY_VALID.

Only gate-passed, checker-supported records leave Module 2, and a version still has one complete result
(no partial handoff). What was dropped or left uncertain is flagged, never hidden.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .assertion import check_assertions
from .context import check_table_rows
from .errors import ExtractionError
from .gates import UnitRecords, canonicalize
from .grounding import resolve_quote

KINDS = (("mentions", "mention_id"), ("mention_links", "link_id"), ("descriptions", "description_id"), ("claims", "claim_id"))
EMPTY = UnitRecords(mentions=[], mention_links=[], descriptions=[], claims=[], evidence_spans=[])


@dataclass
class Salvaged:
    records: UnitRecords
    dropped_ids: list[str]  # draft-local IDs of the records left out
    id_map: dict[str, list[str]] = field(default_factory=dict)  # canonical ID -> draft-local IDs
    table_relations_complete: bool = True


def _subset(draft, keep):
    keep = set(keep)
    return draft.model_copy(update={**{name: [item for index, item in enumerate(getattr(draft, name)) if (name, index) in keep] for name, _ in KINDS},
                                    "uncertainty_notes": [], "empty_reason": None})


def _gated(draft, verified, unit, run_id, profile, id_map=None):
    """Records of the draft when it passes every deterministic gate, else None."""
    try:
        records = canonicalize(draft, verified, unit, run_id, profile, id_map=id_map)
        check_assertions(records, verified, profile.rules)
        check_table_rows(verified, unit, records, require_relations=False)
        return records
    except ExtractionError:
        return None


def salvage_draft(draft, verified, unit, run_id, profile, *, exclude=frozenset()) -> Salvaged:
    if draft is None:
        return Salvaged(EMPTY, [])
    kept = []
    for name, key in KINDS:
        for index, item in enumerate(getattr(draft, name)):
            if getattr(item, key) in exclude:
                continue
            if _gated(_subset(draft, [*kept, (name, index)]), verified, unit, run_id, profile) is not None:
                kept.append((name, index))
    chosen = set(kept)
    dropped = [getattr(item, key) for name, key in KINDS for index, item in enumerate(getattr(draft, name)) if (name, index) not in chosen]
    if not kept:
        return Salvaged(EMPTY, dropped)
    id_map: dict[str, list[str]] = {}
    records = _gated(_subset(draft, kept), verified, unit, run_id, profile, id_map=id_map)
    try:
        check_table_rows(verified, unit, records)
        complete = True
    except ExtractionError:
        complete = False  # a relation the table requires is missing: kept records are still valid
    return Salvaged(records, dropped, id_map, complete)


def supported_ids(check, records, verified, unit) -> set[str]:
    """Record IDs with exactly one SUPPORTED verdict whose evidence resolves in the unit (and, for a
    mention, covers its occurrence), as `check_semantics` requires of every record."""
    if check is None or check.unit_id != unit.unit_id:
        return set()
    ids = set(records.record_ids())
    spans = {m.mention_id: (m.start_char, m.end_char) for m in records.mentions}
    counts = Counter(v.record_id for v in check.verdicts)
    supported = set()
    for verdict in check.verdicts:
        if verdict.record_id not in ids or counts[verdict.record_id] > 1 or verdict.verdict != "SUPPORTED" or not verdict.evidence:
            continue
        try:
            ranges = [resolve_quote(verified, unit, hint)[:2] for hint in verdict.evidence]
        except ExtractionError:
            continue
        if verdict.record_id in spans:
            start, end = spans[verdict.record_id]
            if not any(left <= start and end <= right for left, right in ranges):
                continue
        supported.add(verdict.record_id)
    return supported


def rejected_ids(check, records, unit) -> set[str]:
    """Record IDs a check judged UNSUPPORTED (salvage_unverified KEEP_FLAGGED drops exactly these, unless
    another check of the same draft supported them)."""
    if check is None or check.unit_id != unit.unit_id:
        return set()
    ids = set(records.record_ids())
    return {v.record_id for v in check.verdicts if v.record_id in ids and v.verdict == "UNSUPPORTED"}


def keep_unverified(profile) -> bool:
    return getattr(profile.config, "salvage_unverified", "DROP") == "KEEP_FLAGGED"


def unverified_ids(records, checks, verified, unit) -> list[str]:
    """Kept record IDs without a SUPPORTED verdict (KEEP_FLAGGED only; empty otherwise by construction)."""
    supported = set().union(*(supported_ids(c, records, verified, unit) for c in checks)) if checks else set()
    return sorted(i for i in records.record_ids() if i not in supported)


def settle(draft, verified, unit, run_id, profile, checks, *, exclude=()):
    """Cut the draft to gate-passed records supported by one of `checks` (KEEP_FLAGGED: to gate-passed records
    no check rejected). -> (Salvaged, excluded IDs, canonical IDs still lacking a verdict before any exclusion:
    what a new support check should judge)."""
    exclude = set(exclude)
    first_missing = None
    keep = keep_unverified(profile)
    while True:
        result = salvage_draft(draft, verified, unit, run_id, profile, exclude=exclude)
        supported = set().union(*(supported_ids(c, result.records, verified, unit) for c in checks)) if checks else set()
        if first_missing is None:
            if keep:
                judged = {v.record_id for c in checks if c is not None and c.unit_id == unit.unit_id for v in c.verdicts}
                first_missing = [i for i in result.records.record_ids() if i not in judged]
            else:
                first_missing = [i for i in result.records.record_ids() if i not in supported]
        if keep:
            rejected = set().union(*(rejected_ids(c, result.records, unit) for c in checks)) if checks else set()
            missing = [i for i in result.records.record_ids() if i in rejected and i not in supported]
        else:
            missing = [i for i in result.records.record_ids() if i not in supported]
        if not missing:
            return result, sorted(exclude), first_missing
        more = {local for i in missing for local in result.id_map.get(i, [])} - exclude
        if not more:  # cannot happen (every canonical record comes from a draft record); never loop
            return Salvaged(EMPTY, result.dropped_ids + [i for ids in result.id_map.values() for i in ids]), sorted(exclude), first_missing
        exclude |= more


def drop_mentions(records: UnitRecords, mention_ids) -> UnitRecords:
    """The records without these mentions and everything that references them; unused evidence goes too."""
    gone = set(mention_ids)
    mentions = [m for m in records.mentions if m.mention_id not in gone]
    links = [l for l in records.mention_links if l.from_mention_id not in gone and l.to_mention_id not in gone]
    descriptions = [d for d in records.descriptions if d.subject_mention_id not in gone]
    claims = [c for c in records.claims if c.subject_mention_id not in gone and c.object_mention_id not in gone and not any(q.mention_id in gone for q in c.qualifiers)]
    used = {e for m in mentions for e in m.evidence_ids} | {e for l in links for e in l.evidence_ids} | {e.evidence_id for d in descriptions for e in d.evidence_links}
    used |= {e.evidence_id for c in claims for e in c.evidence_links} | {e for c in claims for q in c.qualifiers for e in q.evidence_ids}
    return UnitRecords(mentions=mentions, mention_links=links, descriptions=descriptions, claims=claims, evidence_spans=[e for e in records.evidence_spans if e.evidence_id in used])


def resolve_type_conflicts(groups):
    """Units that typed the same occurrence differently (TYPE_CONFLICT in `reduce_records`): every mention of
    that occurrence is dropped, with what depends on it. -> (groups, sorted conflicting occurrences)."""
    types = defaultdict(set)
    for group in groups:
        for mention in group.mentions:
            types[(mention.start_char, mention.end_char)].add(mention.entity_type)
    conflicts = sorted(occurrence for occurrence, seen in types.items() if len(seen) > 1)
    if not conflicts:
        return groups, []
    bad = set(conflicts)
    return [drop_mentions(g, {m.mention_id for m in g.mentions if (m.start_char, m.end_char) in bad}) for g in groups], conflicts


def notes_for(unit_id, salvage) -> list[str]:
    """Result uncertainty_notes for one salvaged unit (never prefixed PARTIAL: the result is complete)."""
    trigger = salvage["trigger_code"]
    if salvage["empty"]:
        return [f"UNIT_EMPTY_AFTER_DROP:{unit_id}:{trigger}"]
    notes = [f"UNIT_RECORDS_DROPPED:{unit_id}:{trigger}:{salvage['dropped_count']}"] if salvage["records_dropped"] else []
    if salvage["coverage_incomplete"]:
        notes.append(f"UNIT_COVERAGE_INCOMPLETE:{unit_id}:{trigger}")
    unverified = salvage.get("unverified_record_ids") or []
    if unverified:
        notes.append(f"UNIT_RECORDS_UNVERIFIED:{unit_id}:{len(unverified)}")
        notes.extend(f"RECORD_UNVERIFIED:{record_id}" for record_id in unverified)
    return notes
