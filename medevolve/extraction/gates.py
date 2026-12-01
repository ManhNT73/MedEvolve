"""Canonical records and basic semantic gates used by the direct baseline."""
import re

from medevolve.ingestion.models import Contract, canonical, digest
from .errors import ExtractionError
from .grounding import evidence_for, resolve_quote
from .models import ClaimCandidate, DescriptionCandidate, EvidenceLink, EvidenceSpan, Mention, MentionLink, Qualifier, SourceContext


class UnitRecords(Contract):
    mentions: list[Mention]
    mention_links: list[MentionLink]
    descriptions: list[DescriptionCandidate]
    claims: list[ClaimCandidate]
    evidence_spans: list[EvidenceSpan]

    def record_ids(self):
        return [*[m.mention_id for m in self.mentions], *[m.mention_link_id for m in self.mention_links], *[d.description_candidate_id for d in self.descriptions], *[c.claim_candidate_id for c in self.claims]]


def identity(prefix, run_id, value):
    return prefix + "_" + digest([run_id, value])[:32]


def claim_semantics(claim):
    return {key: value for key, value in claim.model_dump().items() if key not in {"claim_candidate_id", "evidence_links", "relation_surface", "extraction_status", "qualifiers"}} | {"qualifiers": [{key: value for key, value in q.model_dump().items() if key not in {"evidence_ids", "mention_id"}} for q in claim.qualifiers]}


CLAIM_FIELDS = ("subject_mention_id", "object_mention_id", "predicate", "polarity", "modality", "statement_kind", "source_context.attribution", "source_context.author_stance")
# Unambiguous spellings of a claim field that models write instead of the field itself (9router, 2026-11-26:
# `claims[0].predicate`, `claim.object_mention_id`, `author_stance`). Only a prefix naming the claim itself,
# or the bare name of a source_context field, is rewritten. Anything else (`claims[0]`, `relation_surface`)
# names no field and stays an EVIDENCE_FIELD_INVALID for the repair to fix (decision-log 2026-11-26).
FIELD_ALIAS_PREFIX = re.compile(r"(?:claims\[\d+\]|claim)\.(.+)")
SOURCE_CONTEXT_FIELDS = {"attribution": "source_context.attribution", "author_stance": "source_context.author_stance"}


def normalize_field_path(path):
    """(field path to use, True when it was rewritten)."""
    match = FIELD_ALIAS_PREFIX.fullmatch(path)
    value = match[1] if match else path
    value = SOURCE_CONTEXT_FIELDS.get(value, value)
    return value, value != path


# A mention is a term naming one concept (prompts direct.v2 / mentions.v2 / local_support_check.v4). A quote
# with clause punctuation, a list separator, or more words than a term has is a clause, not a term: the
# 2026-11-28 VietMedKG run turned "Bữa ăn cuối nên cách giấc ngủ từ 2 đến 3 giờ" into a local concept
# (decision-log 2026-11-29). Only clear cases are refused here; vague phrases are the checker's job.
MAX_TERM_WORDS = 10      # space-delimited scripts (vi): syllables
MAX_TERM_CHARS_CJK = 20  # zh: no spaces between words
_CLAUSE_PUNCT = re.compile(r"[;!?；！？。，、]|[,.:](?:\s|$)")


def term_problem(surface, language):
    """Why a mention quote cannot be a term, or None."""
    text = surface.strip()
    if _CLAUSE_PUNCT.search(text):
        return "CLAUSE_PUNCTUATION"
    if " " in text:
        return "TOO_MANY_WORDS" if len(text.split()) > MAX_TERM_WORDS else None
    return "TOO_LONG" if language == "zh" and len(text) > MAX_TERM_CHARS_CJK else None


def _failure(record_kind, record_id, exc):
    return {"record_kind": record_kind, "record_id": record_id, "code": exc.code, **({"details": exc.details} if exc.details else {})}


def canonicalize(draft, verified, unit, run_id, profile, *, notes=None, id_map=None):
    """Draft -> canonical unit records, or ExtractionError.

    Every record is checked. On failure the code is that of the first failing record in draft order (the
    code a fail-fast check would have raised), and `details.errors` lists every failing record (draft-local
    ID, code, details), so one repair can fix all of them. `notes` (a list) receives field-path rewrites;
    `id_map` (a dict) receives canonical record ID -> draft-local IDs (several when records merge)."""
    draft_ids = [*[m.mention_id for m in draft.mentions], *[l.link_id for l in draft.mention_links], *[d.description_id for d in draft.descriptions], *[c.claim_id for c in draft.claims]]
    if len(set(draft_ids)) != len(draft_ids):
        raise ExtractionError("DUPLICATE_DRAFT_ID", details={"duplicate_ids": sorted({i for i in draft_ids if draft_ids.count(i) > 1})})
    errors = []
    if draft.uncertainty_notes:
        errors.append({"record_kind": "draft", "record_id": None, "code": "CONTEXT_UNRESOLVED", "details": {"uncertainty_notes": draft.uncertainty_notes}})
    errors.extend({"record_kind": "claim", "record_id": c.claim_id, "code": "CONTEXT_UNRESOLVED", "details": {"uncertainty_notes": c.uncertainty_notes}} for c in draft.claims if c.uncertainty_notes)
    if not errors and not draft_ids and draft.empty_reason not in {"NO_MEDICAL_CONTENT", "NO_TARGET_RECORD", "NO_SUPPORTED_RELATION"}:
        raise ExtractionError("EMPTY_REASON_REQUIRED")
    evidence, mentions, mention_links, descriptions, claims, local_mentions, failed_mentions = {}, [], [], [], [], {}, set()

    def span(hint):
        item = evidence_for(verified, unit, hint)
        item.evidence_id = identity("ev", run_id, [item.document_version_id, item.start_char, item.end_char, item.quote_hash])
        evidence[item.evidence_id] = item
        return item

    def mention_ref(local_id):
        if local_id not in local_mentions:
            raise ExtractionError("DANGLING_REFERENCE", details={"mention_id": local_id, **({"reason": "MENTION_INVALID"} if local_id in failed_mentions else {})})
        return local_mentions[local_id]

    for item in draft.mentions:
        try:
            if item.entity_type not in profile.entities.eligible_types or item.language not in profile.config.supported_languages:
                raise ExtractionError("TYPE_CONFLICT", details={"entity_type": item.entity_type, "language": item.language})
            if (problem := term_problem(item.source.quote, item.language)) is not None:
                raise ExtractionError("MENTION_NOT_A_TERM", details={"reason": problem, "max_words": MAX_TERM_WORDS,
                                                                     "hint": "quote the shortest noun phrase naming one concept, or drop the mention"})
            ev = span(item.source)
        except ExtractionError as exc:
            failed_mentions.add(item.mention_id)
            errors.append(_failure("mention", item.mention_id, exc))
            continue
        mention = Mention(mention_id=identity("m", run_id, [ev.start_char, ev.end_char, item.entity_type]), start_char=ev.start_char, end_char=ev.end_char, surface=item.source.quote, entity_type=item.entity_type, language=item.language, origin_chunk_ids=ev.origin_chunk_ids, evidence_ids=[ev.evidence_id])
        mentions.append(mention)
        local_mentions[item.mention_id] = mention
        if id_map is not None:
            id_map.setdefault(mention.mention_id, []).append(item.mention_id)
    for item in draft.mention_links:
        try:
            left, right = mention_ref(item.from_mention_id), mention_ref(item.to_mention_id)
            if left.mention_id == right.mention_id:
                raise ExtractionError("SELF_MENTION_LINK")
            mention_links.append(MentionLink(mention_link_id=identity("ml", run_id, [left.mention_id, item.link_type, right.mention_id]), from_mention_id=left.mention_id, to_mention_id=right.mention_id, link_type=item.link_type, evidence_ids=sorted({span(h).evidence_id for h in item.evidence})))
            if id_map is not None:
                id_map.setdefault(mention_links[-1].mention_link_id, []).append(item.link_id)
        except ExtractionError as exc:
            errors.append(_failure("mention_link", item.link_id, exc))
    for item in draft.descriptions:
        try:
            subject, ev = mention_ref(item.subject_mention_id), span(item.source)
        except ExtractionError as exc:
            errors.append(_failure("description", item.description_id, exc))
            continue
        descriptions.append(DescriptionCandidate(description_candidate_id=identity("d", run_id, [subject.mention_id, item.description_type, ev.quote]), subject_mention_id=subject.mention_id, text=ev.quote, description_type=item.description_type, language=unit.language, evidence_links=[EvidenceLink(evidence_id=ev.evidence_id, field_path="text", role="CONTEXT", stance="SUPPORTS")]))
        if id_map is not None:
            id_map.setdefault(descriptions[-1].description_candidate_id, []).append(item.description_id)
    for item in draft.claims:
        if item.uncertainty_notes:
            continue  # listed above as CONTEXT_UNRESOLVED
        try:
            claims.append(_claim(item, verified, run_id, profile, span, mention_ref, notes))
            if id_map is not None:
                id_map.setdefault(claims[-1].claim_candidate_id, []).append(item.claim_id)
        except ExtractionError as exc:
            errors.append(_failure("claim", item.claim_id, exc))
    if errors:
        raise ExtractionError(errors[0]["code"], details={**errors[0].get("details", {}), "errors": errors})
    return reduce_records([UnitRecords(mentions=mentions, mention_links=mention_links, descriptions=descriptions, claims=claims, evidence_spans=list(evidence.values()))])


def error_record_ids(details):
    """Draft-local IDs of the records a gate failure names (empty: the failure concerns the whole draft)."""
    errors = (details or {}).get("errors") or []
    if any(e.get("record_id") is None for e in errors):
        return []
    return list(dict.fromkeys(e["record_id"] for e in errors))


def _claim(item, verified, run_id, profile, span, mention_ref, notes):
    subject, obj = mention_ref(item.subject_mention_id), mention_ref(item.object_mention_id)
    # direction_normalization INVERSE_TYPE_PAIR: a DIRECTED claim valid only reversed is turned around below.
    inverted = profile.inverse_pair_permitted(item.predicate, subject.entity_type, obj.entity_type)
    if not inverted and not profile.permits_pair(item.predicate, subject.entity_type, obj.entity_type):
        raise ExtractionError("RELATION_TYPE_INVALID", details={"predicate": item.predicate, "subject_entity_type": subject.entity_type, "object_entity_type": obj.entity_type})
    if item.polarity == "UNDETERMINED" or item.modality == "UNDETERMINED" or item.author_stance == "UNRESOLVED":
        raise ExtractionError("ASSERTION_UNRESOLVED", details={"polarity": item.polarity, "modality": item.modality, "author_stance": item.author_stance})
    swapped = inverted or (profile.relations.relations[item.predicate].direction == "SYMMETRIC" and subject.mention_id > obj.mention_id)
    direction_note = [{"code": "DIRECTION_NORMALIZED", "claim_id": item.claim_id, "predicate": item.predicate,
                       "from": [subject.entity_type, obj.entity_type], "to": [obj.entity_type, subject.entity_type]}] if inverted else []
    if swapped:
        subject, obj = obj, subject
    indexed_qualifiers = []
    for index, raw in enumerate(item.qualifiers):
        ev = span(raw.source)
        applies_to = {"SUBJECT": "OBJECT", "OBJECT": "SUBJECT"}.get(raw.applies_to, raw.applies_to) if swapped else raw.applies_to
        indexed_qualifiers.append((index, Qualifier(type=raw.type, surface=ev.quote, value_text=ev.quote, applies_to=applies_to, evidence_ids=[ev.evidence_id])))
    indexed_qualifiers.sort(key=lambda pair: (pair[1].type, pair[1].applies_to, pair[1].surface))
    index_map = {old: new for new, (old, _) in enumerate(indexed_qualifiers)}
    qualifiers = [q for _, q in indexed_qualifiers]
    links, invalid, rewrites = [], [], []
    for position, raw in enumerate(item.evidence):
        path, rewritten = normalize_field_path(raw.field_path)
        qualifier_path = re.fullmatch(r"qualifiers\[(\d+)\]", path)
        if qualifier_path:
            old_index = int(qualifier_path[1])
            if old_index not in index_map:
                raise ExtractionError("DANGLING_REFERENCE", details={"evidence_index": position, "field_path": raw.field_path, "qualifier_count": len(item.qualifiers)})
            path = f"qualifiers[{index_map[old_index]}]"
        elif path not in CLAIM_FIELDS:
            invalid.append({"evidence_index": position, "field_path": raw.field_path, "role": raw.role})
            continue
        if rewritten:
            rewrites.append({"code": "FIELD_PATH_NORMALIZED", "claim_id": item.claim_id, "evidence_index": position, "from": raw.field_path, "to": path})
        if swapped:
            path = {"subject_mention_id": "object_mention_id", "object_mention_id": "subject_mention_id"}.get(path, path)
        links.append(EvidenceLink(evidence_id=span(raw.source).evidence_id, field_path=path, role=raw.role, stance=raw.stance))
    if invalid:
        raise ExtractionError("EVIDENCE_FIELD_INVALID", details={"invalid": invalid, "allowed": [*CLAIM_FIELDS, "qualifiers[N]"]})
    for index, qualifier in enumerate(qualifiers):
        links.extend(EvidenceLink(evidence_id=e, field_path=f"qualifiers[{index}]", role="QUALIFIER", stance="SUPPORTS") for e in qualifier.evidence_ids)
    roles = {(link.field_path,link.role) for link in links if link.stance == "SUPPORTS"}
    missing = [*([] if ("predicate", "RELATION_CUE") in roles else ["predicate/RELATION_CUE"]),
               *(["polarity/NEGATION_CUE"] if item.polarity == "NEGATIVE" and ("polarity", "NEGATION_CUE") not in roles else []),
               *(["modality/MODALITY_CUE"] if item.modality != "ASSERTED" and ("modality", "MODALITY_CUE") not in roles else [])]
    if missing:
        raise ExtractionError("ASSERTION_EVIDENCE_MISSING", details={"missing": missing})
    if (item.author_stance == "REFUTES" or item.statement_kind == "REPORTED_CLAIM") and not any(l.field_path.startswith("source_context.") for l in links):
        raise ExtractionError("ATTRIBUTION_UNRESOLVED", details={"missing": ["source_context.attribution|source_context.author_stance"]})
    claim = ClaimCandidate(claim_candidate_id="pending", subject_mention_id=subject.mention_id, object_mention_id=obj.mention_id, predicate=item.predicate, relation_surface=item.relation_surface, polarity=item.polarity, modality=item.modality, statement_kind=item.statement_kind, qualifiers=qualifiers, evidence_links=links, source_context=SourceContext(document_version_id=verified.event.document_version_id, source_id=verified.event.source_id, published_at=verified.event.published_at, updated_at_source=verified.event.updated_at_source, attribution=item.attribution, author_stance=item.author_stance, citation_refs=item.citation_refs))
    claim.claim_candidate_id = identity("c", run_id, claim_semantics(claim))
    if notes is not None:
        notes.extend([*direction_note, *rewrites])
    return claim


def merge_links(left, right):
    stances = {}
    for link in [*left, *right]:
        key = (link.evidence_id, link.field_path, link.role)
        if key in stances and stances[key] != link.stance:
            raise ExtractionError("EVIDENCE_STANCE_CONFLICT")
        stances[key] = link.stance
    values = {canonical(link.model_dump()): link for link in [*left, *right]}
    return [values[key] for key in sorted(values)]


def reduce_records(groups):
    mentions, links, descriptions, claims, evidence, types = {}, {}, {}, {}, {}, {}
    for group in groups:
        for item in group.evidence_spans:
            if item.evidence_id in evidence:
                evidence[item.evidence_id].origin_chunk_ids = sorted(set(evidence[item.evidence_id].origin_chunk_ids + item.origin_chunk_ids))
            else:
                evidence[item.evidence_id] = item.model_copy(deep=True)
        for item in group.mentions:
            occurrence = (item.start_char, item.end_char)
            if occurrence in types and types[occurrence] != item.entity_type:
                raise ExtractionError("TYPE_CONFLICT")
            types[occurrence] = item.entity_type
            if item.mention_id in mentions:
                old = mentions[item.mention_id]
                if old.language != item.language:
                    raise ExtractionError("TYPE_CONFLICT")
                old.evidence_ids = sorted(set(old.evidence_ids + item.evidence_ids))
                old.origin_chunk_ids = sorted(set(old.origin_chunk_ids + item.origin_chunk_ids))
            else:
                mentions[item.mention_id] = item.model_copy(deep=True)
        for item in group.mention_links:
            if item.mention_link_id in links:
                links[item.mention_link_id].evidence_ids = sorted(set(links[item.mention_link_id].evidence_ids + item.evidence_ids))
            else:
                links[item.mention_link_id] = item.model_copy(deep=True)
        for item in group.descriptions:
            if item.description_candidate_id in descriptions:
                descriptions[item.description_candidate_id].evidence_links = merge_links(descriptions[item.description_candidate_id].evidence_links, item.evidence_links)
            else:
                descriptions[item.description_candidate_id] = item.model_copy(deep=True)
        for item in group.claims:
            if item.claim_candidate_id in claims:
                old = claims[item.claim_candidate_id]
                old.evidence_links = merge_links(old.evidence_links, item.evidence_links)
                for left, right in zip(old.qualifiers, item.qualifiers):
                    left.evidence_ids = sorted(set(left.evidence_ids + right.evidence_ids))
            else:
                claims[item.claim_candidate_id] = item.model_copy(deep=True)
                claims[item.claim_candidate_id].evidence_links = merge_links([], item.evidence_links)
    return UnitRecords(mentions=sorted(mentions.values(), key=lambda m: (m.start_char, m.end_char, m.entity_type)), mention_links=[links[k] for k in sorted(links)], descriptions=[descriptions[k] for k in sorted(descriptions)], claims=[claims[k] for k in sorted(claims)], evidence_spans=sorted(evidence.values(), key=lambda e: (e.start_char, e.end_char, e.evidence_id)))


def checked_empty_reason(draft, records):
    """The draft's empty_reason as the support checker sees it: only for an empty draft. A draft with records
    and an empty_reason (e.g. NO_SUPPORTED_RELATION next to 13 mentions, model bio 2026-11-26) made the
    checker answer as for an empty extraction: no verdicts, empty_supported=true (v5)."""
    return None if records.record_ids() else draft.empty_reason


def verdict_coverage(check, ids):
    """How the checker's verdict IDs differ from the supplied record IDs (all empty = one verdict each)."""
    given = [v.record_id for v in check.verdicts]
    return {"missing": [i for i in ids if i not in set(given)], "unexpected": sorted({i for i in given if i not in set(ids)}),
            "duplicated": sorted({i for i in given if given.count(i) > 1})}


def merge_checks(first, completion):
    """A support check completed by a second call that judged only the records the first one left out
    (runtime extraction-agent-v5). Coverage and notes are conservative: both calls must agree."""
    return first.model_copy(update={"verdicts": [*first.verdicts, *completion.verdicts], "coverage_complete": first.coverage_complete and completion.coverage_complete,
                                    "empty_supported": first.empty_supported and completion.empty_supported, "uncertainty_notes": [*first.uncertainty_notes, *completion.uncertainty_notes]})


def check_semantics(check, records, verified, unit):
    ids = records.record_ids()
    coverage = verdict_coverage(check, ids)
    if check.unit_id != unit.unit_id or any(coverage.values()):
        # Which IDs are missing / not supplied / repeated: a checker omission is fixed by checking the missing
        # records again, not by repairing the draft (decision-log 2026-11-26, v5).
        raise ExtractionError("CHECKER_REFERENCES_INVALID", details={"unit_id_matches": check.unit_id == unit.unit_id, **coverage})
    # `empty_supported` only judges an EMPTY extraction. When records exist it carries no information and
    # is ignored (decision 2026-11-24, docs/decision-log.md): support is decided per record below, every
    # verdict must be SUPPORTED with evidence that resolves in the unit, and coverage must be complete.
    if not check.coverage_complete or check.uncertainty_notes or (not ids and not check.empty_supported):
        raise ExtractionError("SEMANTIC_COVERAGE_UNRESOLVED", details={"coverage_complete":check.coverage_complete,"empty_supported":check.empty_supported,"uncertainty_notes":check.uncertainty_notes})
    mention_spans = {m.mention_id: (m.start_char, m.end_char) for m in records.mentions}
    rejected = [v for v in check.verdicts if v.verdict != "SUPPORTED" or not v.evidence]
    if rejected:
        # `verdict` = the first rejection (as before); `verdicts` = all of them, for one repair.
        first = rejected[0]
        raise ExtractionError("UNSUPPORTED_EXTRACTION" if first.verdict == "UNSUPPORTED" else "SEMANTIC_SUPPORT_UNRESOLVED", details={"verdict": first.model_dump(), "verdicts": [v.model_dump() for v in rejected]})
    for verdict in check.verdicts:
        ranges = [resolve_quote(verified, unit, hint)[:2] for hint in verdict.evidence]
        if verdict.record_id in mention_spans:
            start, end = mention_spans[verdict.record_id]
            if not any(left <= start and end <= right for left, right in ranges):
                raise ExtractionError("CHECKER_OCCURRENCE_MISMATCH")
