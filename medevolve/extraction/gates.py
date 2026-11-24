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


def canonicalize(draft, verified, unit, run_id, profile):
    draft_ids = [*[m.mention_id for m in draft.mentions], *[l.link_id for l in draft.mention_links], *[d.description_id for d in draft.descriptions], *[c.claim_id for c in draft.claims]]
    if len(set(draft_ids)) != len(draft_ids):
        raise ExtractionError("DUPLICATE_DRAFT_ID")
    if draft.uncertainty_notes or any(c.uncertainty_notes for c in draft.claims):
        raise ExtractionError("CONTEXT_UNRESOLVED")
    if not draft_ids and draft.empty_reason not in {"NO_MEDICAL_CONTENT", "NO_TARGET_RECORD", "NO_SUPPORTED_RELATION"}:
        raise ExtractionError("EMPTY_REASON_REQUIRED")
    evidence, mentions, mention_links, descriptions, claims, local_mentions = {}, [], [], [], [], {}

    def span(hint):
        item = evidence_for(verified, unit, hint)
        item.evidence_id = identity("ev", run_id, [item.document_version_id, item.start_char, item.end_char, item.quote_hash])
        evidence[item.evidence_id] = item
        return item

    def mention_ref(local_id):
        if local_id not in local_mentions:
            raise ExtractionError("DANGLING_REFERENCE")
        return local_mentions[local_id]

    for item in draft.mentions:
        if item.entity_type not in profile.entities.eligible_types or item.language not in profile.config.supported_languages:
            raise ExtractionError("TYPE_CONFLICT")
        ev = span(item.source)
        mention = Mention(mention_id=identity("m", run_id, [ev.start_char, ev.end_char, item.entity_type]), start_char=ev.start_char, end_char=ev.end_char, surface=item.source.quote, entity_type=item.entity_type, language=item.language, origin_chunk_ids=ev.origin_chunk_ids, evidence_ids=[ev.evidence_id])
        mentions.append(mention)
        local_mentions[item.mention_id] = mention
    for item in draft.mention_links:
        left, right = mention_ref(item.from_mention_id), mention_ref(item.to_mention_id)
        if left.mention_id == right.mention_id:
            raise ExtractionError("SELF_MENTION_LINK")
        mention_links.append(MentionLink(mention_link_id=identity("ml", run_id, [left.mention_id, item.link_type, right.mention_id]), from_mention_id=left.mention_id, to_mention_id=right.mention_id, link_type=item.link_type, evidence_ids=sorted({span(h).evidence_id for h in item.evidence})))
    for item in draft.descriptions:
        subject, ev = mention_ref(item.subject_mention_id), span(item.source)
        descriptions.append(DescriptionCandidate(description_candidate_id=identity("d", run_id, [subject.mention_id, item.description_type, ev.quote]), subject_mention_id=subject.mention_id, text=ev.quote, description_type=item.description_type, language=unit.language, evidence_links=[EvidenceLink(evidence_id=ev.evidence_id, field_path="text", role="CONTEXT", stance="SUPPORTS")]))
    for item in draft.claims:
        subject, obj = mention_ref(item.subject_mention_id), mention_ref(item.object_mention_id)
        if not profile.permits_pair(item.predicate, subject.entity_type, obj.entity_type):
            raise ExtractionError("RELATION_TYPE_INVALID")
        if item.polarity == "UNDETERMINED" or item.modality == "UNDETERMINED" or item.author_stance == "UNRESOLVED":
            raise ExtractionError("ASSERTION_UNRESOLVED")
        swapped = profile.relations.relations[item.predicate].direction == "SYMMETRIC" and subject.mention_id > obj.mention_id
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
        links = []
        allowed_fields = {"subject_mention_id", "object_mention_id", "predicate", "polarity", "modality", "statement_kind", "source_context.attribution", "source_context.author_stance"}
        for raw in item.evidence:
            path = raw.field_path
            qualifier_path = re.fullmatch(r"qualifiers\[(\d+)\]", path)
            if qualifier_path:
                old_index = int(qualifier_path[1])
                if old_index not in index_map:
                    raise ExtractionError("DANGLING_REFERENCE")
                path = f"qualifiers[{index_map[old_index]}]"
            elif path not in allowed_fields:
                raise ExtractionError("EVIDENCE_FIELD_INVALID")
            if swapped:
                path = {"subject_mention_id": "object_mention_id", "object_mention_id": "subject_mention_id"}.get(path, path)
            links.append(EvidenceLink(evidence_id=span(raw.source).evidence_id, field_path=path, role=raw.role, stance=raw.stance))
        for index, qualifier in enumerate(qualifiers):
            links.extend(EvidenceLink(evidence_id=e, field_path=f"qualifiers[{index}]", role="QUALIFIER", stance="SUPPORTS") for e in qualifier.evidence_ids)
        roles = {(link.field_path,link.role) for link in links if link.stance == "SUPPORTS"}
        if ("predicate","RELATION_CUE") not in roles or (item.polarity == "NEGATIVE" and ("polarity","NEGATION_CUE") not in roles) or (item.modality != "ASSERTED" and ("modality","MODALITY_CUE") not in roles):
            raise ExtractionError("ASSERTION_EVIDENCE_MISSING")
        if (item.author_stance == "REFUTES" or item.statement_kind == "REPORTED_CLAIM") and not any(l.field_path.startswith("source_context.") for l in links):
            raise ExtractionError("ATTRIBUTION_UNRESOLVED")
        claim = ClaimCandidate(claim_candidate_id="pending", subject_mention_id=subject.mention_id, object_mention_id=obj.mention_id, predicate=item.predicate, relation_surface=item.relation_surface, polarity=item.polarity, modality=item.modality, statement_kind=item.statement_kind, qualifiers=qualifiers, evidence_links=links, source_context=SourceContext(document_version_id=verified.event.document_version_id, source_id=verified.event.source_id, published_at=verified.event.published_at, updated_at_source=verified.event.updated_at_source, attribution=item.attribution, author_stance=item.author_stance, citation_refs=item.citation_refs))
        claim.claim_candidate_id = identity("c", run_id, claim_semantics(claim))
        claims.append(claim)
    return reduce_records([UnitRecords(mentions=mentions, mention_links=mention_links, descriptions=descriptions, claims=claims, evidence_spans=list(evidence.values()))])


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


def check_semantics(check, records, verified, unit):
    ids = records.record_ids()
    if check.unit_id != unit.unit_id or len(check.verdicts) != len(ids) or {v.record_id for v in check.verdicts} != set(ids):
        raise ExtractionError("CHECKER_REFERENCES_INVALID")
    # `empty_supported` only judges an EMPTY extraction. When records exist it carries no information and
    # is ignored (decision 2026-11-24, docs/decision-log.md): support is decided per record below, every
    # verdict must be SUPPORTED with evidence that resolves in the unit, and coverage must be complete.
    if not check.coverage_complete or check.uncertainty_notes or (not ids and not check.empty_supported):
        raise ExtractionError("SEMANTIC_COVERAGE_UNRESOLVED", details={"coverage_complete":check.coverage_complete,"empty_supported":check.empty_supported,"uncertainty_notes":check.uncertainty_notes})
    mention_spans = {m.mention_id: (m.start_char, m.end_char) for m in records.mentions}
    for verdict in check.verdicts:
        if verdict.verdict != "SUPPORTED" or not verdict.evidence:
            raise ExtractionError("UNSUPPORTED_EXTRACTION" if verdict.verdict == "UNSUPPORTED" else "SEMANTIC_SUPPORT_UNRESOLVED", details={"verdict":verdict.model_dump()})
        ranges = [resolve_quote(verified, unit, hint)[:2] for hint in verdict.evidence]
        if verdict.record_id in mention_spans:
            start, end = mention_spans[verdict.record_id]
            if not any(left <= start and end <= right for left, right in ranges):
                raise ExtractionError("CHECKER_OCCURRENCE_MISMATCH")
