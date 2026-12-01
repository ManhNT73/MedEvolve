"""Layered validation gates V0–V6 (§8.2) and the decision they imply (§8.3, §8.4).

Each gate returns a `GateResult` whose optional `disposition` says what the gate
requires (REJECTED / NEEDS_MORE_EVIDENCE / PENDING_REVIEW). The most severe
disposition wins (`DECISION_SEVERITY`); with none the proposal is ACCEPTED.
Gates only read: the KG snapshot, the ledger facts and upstream records were
gathered beforehand (`context.gather_inputs`). The judge is the only gate that
may call a model, and it never sees Module 4's own risk/flag decision.

Invariants enforced here regardless of configuration:
  * a candidate/RELATED/NIL match never becomes a DENOTES link (§9.2 rule 4);
  * NIL/RELATED never forces a MeSH ID: provisional IDs must be the deterministic
    local ID, never an existing record (§6.3);
  * evidence spans that do not match the source text reject the proposal (§18.1);
  * official MeSH content is never a mutation target (§9.2 rule 1);
  * MERGE_LOCAL and high-risk claims always need a human (§8.4);
  * language scope (local-layer-design.md §4): information in vi/zh reaches MeSH (VI–EN, ZH–EN) or a
    local concept of its own language (VI–VI, ZH–ZH) only; local concepts are created from vi/zh
    sources, and relations/merges between local concepts stay within one language.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from medevolve.domain.enums import (
    CONCEPT_REF_KINDS,
    DECISION_SEVERITY,
    MUTATING_ACTIONS,
    RESOLVABLE_MAPPING_TYPES,
    TYPED_RELATION_MAPPING_TYPES,
    CandidateRelation,
    CorroborationStatus,
    GateId,
    GateStatus,
    JudgeVerdict,
    Language,
    MappingType,
    ProposalStatus,
    RefKind,
    ReviewFlag,
    RiskLevel,
    Stance,
    TemporalStatus,
    UpdateAction,
    ValidationDecision,
)
from medevolve.domain.errors import OfficialMeshMutationError
from medevolve.domain.extraction import claim_evidence, description_evidence
from medevolve.domain.hashing import local_concept_id_from_key, proposal_id_from_key, sha256_hex
from medevolve.domain.local_layer import concept_pair_allowed, local_pair_allowed, scope_language
from medevolve.domain.normalization import (
    description_content_hash,
    normalize_qualifiers,
    normalize_surface,
    qualifiers_hash,
)
from medevolve.domain.policies import assert_no_official_mesh_mutation
from medevolve.domain.ports import KGSnapshotReader
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref
from medevolve.domain.validation import GateResult, JudgeRecord, SemanticConsistency
from medevolve.enrichment.deduplicator import provisional_dedup_key
from medevolve.validation.config import RISK_ORDER, ValidationPolicyConfig
from medevolve.validation.context import ValidationInputs
from medevolve.validation.judge import EvidenceQuote, JudgeRequest, SemanticJudge

D = ValidationDecision
A = UpdateAction

# Only the LLM/lexical judge may be overruled by an expert (§8.5). A rejection by any other
# gate (schema, evidence span, provenance, ontology, graph integrity) cannot be reopened.
HUMAN_OVERRIDABLE_GATES: frozenset[GateId] = frozenset({GateId.V4_SEMANTIC})
ACCEPTED_LIKE: frozenset[ProposalStatus] = frozenset(
    {ProposalStatus.ACCEPTED, ProposalStatus.APPROVED_BY_HUMAN, ProposalStatus.APPLYING, ProposalStatus.APPLIED}
)
_NON_MUTATING_DECISION = {
    A.REJECT: D.REJECTED,
    A.VERIFY_MORE: D.NEEDS_MORE_EVIDENCE,
    A.HUMAN_REVIEW: D.PENDING_REVIEW,
    # Nothing to write; accepting it lets Module 6 collect its additional evidence.
    A.NO_OP: D.ACCEPTED,
}
_TEMPORAL = {
    "CURRENT": TemporalStatus.CURRENT_UNCONFIRMED,
    "SUPERSEDED": TemporalStatus.SUPERSEDED,
    "SOURCE_REMOVED": TemporalStatus.RETRACTED_BY_SOURCE,
    "RETRACTED": TemporalStatus.RETRACTED_BY_SOURCE,
}


def _worse(a: D | None, b: D | None) -> D | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if DECISION_SEVERITY[a] >= DECISION_SEVERITY[b] else b


class _Gate:
    def __init__(self, gate: GateId):
        self.gate = gate
        self.codes: list[str] = []
        self.details: dict[str, Any] = {}
        self.disposition: D | None = None
        self.failed = False
        self.warned = False

    def fail(self, code: str, disposition: D, **details: Any) -> None:
        self.failed = True
        self._add(code, disposition, details)

    def warn(self, code: str, disposition: D | None = None, **details: Any) -> None:
        self.warned = True
        self._add(code, disposition, details)

    def _add(self, code: str, disposition: D | None, details: dict[str, Any]) -> None:
        if code not in self.codes:
            self.codes.append(code)
        self.disposition = _worse(self.disposition, disposition)
        if details:
            self.details.setdefault(code, []).append(details)

    def result(self) -> GateResult:
        status = GateStatus.FAIL if self.failed else GateStatus.WARN if self.warned else GateStatus.PASS
        return GateResult(gate=self.gate, status=status, disposition=self.disposition, codes=self.codes,
                          details=self.details)


def _skipped(gate: GateId, code: str) -> GateResult:
    return GateResult(gate=gate, status=GateStatus.SKIPPED, codes=[code])


@dataclass
class GateContext:
    config: ValidationPolicyConfig
    kg: KGSnapshotReader
    inputs: ValidationInputs
    judge: SemanticJudge

    @property
    def proposal(self) -> UpdateProposal:
        return self.inputs.proposal

    def resolve(self, ref: Ref | None) -> Ref | None:
        """Paper §2: retired identifiers resolve through MERGE redirects to the surviving concept."""
        if ref is None or ref.kind not in CONCEPT_REF_KINDS:
            return ref
        return self.kg.resolve_concept(ref) or ref


@dataclass
class GateRun:
    gates: list[GateResult]
    decision: D
    reasons: list[str]
    review_reasons: list[str]
    risk_level: RiskLevel
    temporal_status: TemporalStatus
    corroboration: CorroborationStatus
    source_policy_passed: bool
    semantic_consistency: SemanticConsistency
    evidence_grounded: bool
    judge: JudgeRecord | None = None
    extra: dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------- V0


def v0_schema(ctx: GateContext) -> GateResult:
    g = _Gate(GateId.V0_SCHEMA)
    p = ctx.proposal
    try:
        # §16.5 guard first, so a forged official-field edit is named as such.
        assert_no_official_mesh_mutation(p.action, p.target_ref, p.payload)
    except (OfficialMeshMutationError, ValueError) as exc:
        g.fail("OFFICIAL_MESH_MUTATION", D.REJECTED, error=str(exc)[:500])
    try:
        # Re-run the whole contract (payload type per action, evidence rule) on the stored form.
        UpdateProposal.model_validate(p.model_dump(mode="json"))
    except (ValidationError, ValueError) as exc:
        if "OFFICIAL_MESH_MUTATION" not in g.codes:
            g.fail("SCHEMA_INVALID", D.REJECTED, error=str(exc)[:500])
    if p.proposal_id != proposal_id_from_key(p.idempotency_key):
        g.fail("PROPOSAL_ID_MISMATCH", D.REJECTED)
    supported = {lang.value for lang in ctx.config.supported_languages}
    language = p.payload.get("language")
    if language is not None and language not in supported:
        g.fail("UNSUPPORTED_LANGUAGE", D.REJECTED, language=language)
    if ctx.inputs.extraction is not None and ctx.inputs.extraction.language not in supported:
        g.fail("UNSUPPORTED_LANGUAGE", D.REJECTED, language=ctx.inputs.extraction.language)
    return g.result()


# ------------------------------------------------------------------- V1


def v1_evidence(ctx: GateContext) -> GateResult:
    g = _Gate(GateId.V1_EVIDENCE_SPAN)
    p, inp = ctx.proposal, ctx.inputs
    if not p.evidence_ids:
        return _skipped(GateId.V1_EVIDENCE_SPAN, "NO_EVIDENCE_CITED")
    if inp.extraction is None:
        g.fail("EXTRACTION_NOT_FOUND", D.REJECTED, extraction_run_id=p.extraction_run_id)
        return g.result()
    if inp.extraction.document_version_id != p.document_version_id:
        g.fail("EXTRACTION_VERSION_MISMATCH", D.REJECTED)

    for ev in inp.evidence.values():
        if ev.span is None:
            g.fail("EVIDENCE_NOT_IN_EXTRACTION", D.REJECTED, evidence_id=ev.evidence_id)
        elif ev.document is None:
            g.fail("SOURCE_TEXT_NOT_FOUND", D.REJECTED, evidence_id=ev.evidence_id,
                   document_version_id=ev.span.document_version_id)
        elif sha256_hex(ev.document.text) != ev.document.text_hash:
            g.fail("DOCUMENT_TEXT_HASH_MISMATCH", D.REJECTED, document_version_id=ev.document.document_version_id)
        elif ev.quote is None:
            g.fail("EVIDENCE_OFFSET_OUT_OF_RANGE", D.REJECTED, evidence_id=ev.evidence_id)
        elif ev.quote != ev.span.quote or sha256_hex(ev.quote) != ev.span.quote_hash:
            # Offsets are code points on the fixed normalized text; any drift is a mis-quote.
            g.fail("EVIDENCE_HASH_MISMATCH", D.REJECTED, evidence_id=ev.evidence_id)

    if p.action in MUTATING_ACTIONS:
        _fidelity(g, ctx)
    return g.result()


def _fidelity(g: _Gate, ctx: GateContext) -> None:
    """The proposal must say what the extraction says (no silent edits, no dropped qualifiers)."""
    p, inp = ctx.proposal, ctx.inputs
    kind = p.subject_ref.kind
    if kind is RefKind.MENTION:
        m = inp.mention
        if m is None:
            g.fail("MENTION_NOT_FOUND", D.REJECTED, mention_id=p.subject_ref.id)
            return
        cited = [inp.evidence[e] for e in m.evidence_ids if e in inp.evidence]
        located = [ev for ev in cited if ev.document is not None and ev.span is not None]
        if not cited:
            g.fail("MENTION_EVIDENCE_NOT_CITED", D.REJECTED, evidence_ids=list(m.evidence_ids))
        elif located:
            if located[0].document.text[m.start_char : m.end_char] != m.surface:
                g.fail("MENTION_OFFSET_MISMATCH", D.REJECTED, mention_id=m.mention_id)
            if not any(ev.span.start_char <= m.start_char and m.end_char <= ev.span.end_char for ev in located):
                g.fail("MENTION_OUTSIDE_EVIDENCE", D.REJECTED, mention_id=m.mention_id)
        surface = p.payload.get("surface", p.payload.get("preferred_label"))
        if surface is not None and surface != m.surface:
            g.fail("PAYLOAD_SURFACE_MISMATCH", D.REJECTED, payload=surface, mention=m.surface)
    elif kind is RefKind.DESCRIPTION_CANDIDATE:
        d = inp.description
        if d is None:
            g.fail("DESCRIPTION_CANDIDATE_NOT_FOUND", D.REJECTED)
            return
        if not set(p.evidence_ids) <= set(description_evidence(d)):
            g.fail("EVIDENCE_NOT_OF_CANDIDATE", D.REJECTED)
        if p.action is A.ENRICH_DESCRIPTION and (p.payload["text"] != d.text or p.payload["language"] != d.language):
            g.fail("PAYLOAD_TEXT_MISMATCH", D.REJECTED)
    elif kind is RefKind.CLAIM_CANDIDATE:
        c = inp.claim
        if c is None:
            g.fail("CLAIM_CANDIDATE_NOT_FOUND", D.REJECTED)
            return
        if not set(p.evidence_ids) <= set(claim_evidence(c)):
            g.fail("EVIDENCE_NOT_OF_CANDIDATE", D.REJECTED)
        if c.extraction_status != "READY_FOR_ALIGNMENT":
            g.fail("UNSUPPORTED_EXTRACTION", D.REJECTED)
        if p.action is A.ENRICH_CLAIM:
            pl = p.payload
            extracted = (c.predicate, c.polarity, c.modality, c.statement_kind, c.source_context.author_stance)
            proposed = (pl["predicate"], pl["polarity"], pl.get("modality"), pl.get("statement_kind"), pl.get("author_stance"))
            if proposed != extracted:
                # Includes the assertion (modality, statement kind, author stance): "may" must not become "does".
                g.fail("CLAIM_CHANGED_FROM_EXTRACTION", D.REJECTED)
            if normalize_qualifiers(pl.get("qualifiers", [])) != normalize_qualifiers(c.qualifiers):
                g.fail("QUALIFIERS_NOT_PRESERVED", D.REJECTED)


# ------------------------------------------------------------------- V2


def v2_provenance(ctx: GateContext) -> tuple[GateResult, TemporalStatus, bool]:
    g = _Gate(GateId.V2_PROVENANCE)
    p, inp, cfg = ctx.proposal, ctx.inputs, ctx.config
    if not p.evidence_ids:
        return _skipped(GateId.V2_PROVENANCE, "NO_EVIDENCE_CITED"), TemporalStatus.UNKNOWN, False

    for ev in inp.evidence.values():
        if ev.span is not None and ev.span.document_version_id != p.document_version_id:
            g.fail("EVIDENCE_FROM_OTHER_DOCUMENT_VERSION", D.REJECTED, evidence_id=ev.evidence_id)

    version = inp.versions.get(p.document_version_id)
    if version is None:
        g.fail("DOCUMENT_VERSION_NOT_FOUND", D.REJECTED, document_version_id=p.document_version_id)
        return g.result(), TemporalStatus.UNKNOWN, False

    source_ok = True
    source = inp.sources.get(version.source_id)
    if source is None:
        g.fail("SOURCE_NOT_REGISTERED", D.REJECTED, source_id=version.source_id)
        source_ok = False
    else:
        g.details["source"] = {"source_id": source.source_id, "trust_tier": source.trust_tier}
        if not (source.approved and source.enabled):
            g.fail("SOURCE_NOT_APPROVED", D.REJECTED)
            source_ok = False
        if not source.allow_store:
            g.fail("SOURCE_STORAGE_NOT_ALLOWED", D.REJECTED)
            source_ok = False
        if source.trust_tier in cfg.rejected_trust_tiers:
            g.fail("SOURCE_TIER_REJECTED", D.REJECTED, trust_tier=source.trust_tier)
            source_ok = False
        elif source.trust_tier not in cfg.auto_accept_trust_tiers:
            g.warn("SOURCE_TIER_NOT_AUTO_ACCEPTED", D.PENDING_REVIEW, trust_tier=source.trust_tier)
        license_text = (source.license_policy or "").upper()
        if not license_text or any(m.upper() in license_text for m in cfg.unverified_license_markers):
            g.warn("LICENSE_UNVERIFIED", D.PENDING_REVIEW)

    temporal = _TEMPORAL.get(version.status, TemporalStatus.UNKNOWN)
    disposition = cfg.temporal_dispositions[temporal]
    if disposition is not None:
        code = f"TEMPORAL_{temporal.value}"
        if disposition is D.PENDING_REVIEW:
            g.warn(code, disposition, superseded_by=version.superseded_by)
        else:
            g.fail(code, disposition, superseded_by=version.superseded_by)
    return g.result(), temporal, source_ok


# ------------------------------------------------------------------- V3


def _concept(g: _Gate, ctx: GateContext, ref: Ref | None, role: str) -> None:
    """Paper §2: every referenced concept must exist in the current graph (or resolve to an existing
    one through MERGE redirects). A concept promised by a failed dependency is named as such."""
    kg = ctx.kg
    if ref is None:
        g.fail(f"{role}_MISSING", D.REJECTED)
    elif ref.kind not in CONCEPT_REF_KINDS:
        g.fail(f"{role}_NOT_A_CONCEPT", D.REJECTED, kind=ref.kind.value)
    elif not kg.concept_exists(ref):
        resolved = kg.resolve_concept(ref)
        if resolved is not None:
            g.warn("CONCEPT_RESOLVED_THROUGH_MERGE", role=role, ref=ref.key(), resolved=resolved.key())
        elif ctx.inputs.failed_dependencies:
            g.fail("DEPENDENCY_REJECTED", D.REJECTED, role=role, ref=ref.key(),
                   dependencies=ctx.inputs.failed_dependencies)
        else:
            g.fail(f"{role}_NOT_IN_KG", D.REJECTED, ref=ref.key())


def _provisional_id(label: str, language: str, entity_type: str) -> str:
    return local_concept_id_from_key(provisional_dedup_key(normalize_surface(label), Language(language), entity_type))


def v3_ontology(ctx: GateContext) -> GateResult:
    g = _Gate(GateId.V3_ONTOLOGY)
    p, inp, kg, pl = ctx.proposal, ctx.inputs, ctx.kg, ctx.proposal.payload
    a = inp.alignment

    if p.action in (A.LINK, A.ENRICH_LEXICAL):
        if pl["mapping_type"] not in {t.value for t in RESOLVABLE_MAPPING_TYPES}:
            # §9.2 rule 4 / §18.1: RELATED (even with a high cosine) or NIL never becomes a DENOTES link.
            g.fail("NON_EXACT_MAPPING_CANNOT_LINK", D.REJECTED, mapping_type=pl["mapping_type"])
        _concept(g, ctx, p.target_ref, "TARGET")
        if p.action is A.LINK and not kg.entity_exists(Ref(kind=RefKind.LEXICAL_TERM, id=pl["term_id"])):
            g.fail("TERM_NOT_IN_KG", D.REJECTED, term_id=pl["term_id"])
        _alignment_supports_link(g, ctx)

    elif p.action is A.LINK_RELATION:
        _link_relation(g, ctx)

    elif p.action is A.CREATE_PROVISIONAL:
        if pl["source_mapping_type"] in {t.value for t in RESOLVABLE_MAPPING_TYPES}:
            g.fail("EXACT_MAPPING_MUST_NOT_CREATE_CONCEPT", D.REJECTED)
        if pl["label_norm"] != normalize_surface(pl["preferred_label"]):
            g.fail("LABEL_NORM_MISMATCH", D.REJECTED)
        if pl["proposed_local_concept_id"] != _provisional_id(pl["preferred_label"], pl["language"], pl["entity_type"]):
            g.fail("PROVISIONAL_ID_NOT_DETERMINISTIC", D.REJECTED)
        if p.alignment_run_id and a is None:
            g.fail("ALIGNMENT_NOT_FOUND", D.REJECTED)
        elif a is not None and a.mapping_type.value != pl["source_mapping_type"]:
            g.fail("ALIGNMENT_MISMATCH", D.REJECTED, alignment=a.mapping_type.value)

    elif p.action is A.ENRICH_DESCRIPTION:
        _concept(g, ctx, p.target_ref, "TARGET")
        if pl["content_hash"] != description_content_hash(pl["text"]):
            g.fail("CONTENT_HASH_MISMATCH", D.REJECTED)

    elif p.action is A.ENRICH_CLAIM:
        subject, obj = Ref.model_validate(pl["subject_ref"]), Ref.model_validate(pl["object_ref"])
        _concept(g, ctx, subject, "CLAIM_SUBJECT")
        _concept(g, ctx, obj, "CLAIM_OBJECT")
        if p.target_ref != subject:
            g.fail("TARGET_IS_NOT_CLAIM_SUBJECT", D.REJECTED)
        if pl["predicate"] not in ctx.config.allowed_predicates:
            g.fail("PREDICATE_NOT_ALLOWED", D.REJECTED, predicate=pl["predicate"])
        if pl["qualifiers_hash"] != qualifiers_hash(pl.get("qualifiers", {})):
            g.fail("QUALIFIERS_HASH_MISMATCH", D.REJECTED)

    elif p.action is A.MERGE_LOCAL:
        survivor, merged = Ref.model_validate(pl["survivor_ref"]), Ref.model_validate(pl["merged_ref"])
        _concept(g, ctx, survivor, "MERGE_SURVIVOR")
        _concept(g, ctx, merged, "MERGE_MERGED")
        if not kg.concept_exists(merged):
            # Merging needs the live record, not something a redirect leads to.
            g.fail("MERGE_MERGED_ALREADY_RETIRED", D.REJECTED, ref=merged.key())
        if survivor == merged:
            g.fail("MERGE_SELF", D.REJECTED)
        if pl["semantic_relation"] not in (CandidateRelation.EXACT.value, CandidateRelation.SYNONYM.value):
            g.fail("MERGE_WITHOUT_EQUIVALENCE", D.REJECTED)

    elif p.action is A.ATTACH_EVIDENCE:
        entity = Ref.model_validate(pl["entity_ref"])
        if not kg.entity_exists(entity):
            g.fail("ENTITY_NOT_IN_KG", D.REJECTED, ref=entity.key())
        if p.target_ref != entity:
            g.fail("TARGET_IS_NOT_ENTITY", D.REJECTED)
    _language_scope(g, ctx)
    return g.result()


def _language_scope(g: _Gate, ctx: GateContext) -> None:
    """local-layer-design.md §4: only VI–EN, VI–VI, ZH–EN and ZH–ZH. Rejections are final (the
    proposal is out of the system's scope, not a judgement a reviewer could overrule)."""
    p, pl, kg, inp = ctx.proposal, ctx.proposal.payload, ctx.kg, ctx.inputs
    source_language = inp.extraction.language if inp.extraction is not None else None

    def local_language(ref: Ref) -> str | None:
        lc = kg.get_local_concept(ref)
        return lc.language.value if lc is not None else None

    def check(ref: Ref | None, role: str, language: str | None) -> None:
        if ref is None or ref.kind not in CONCEPT_REF_KINDS:
            return
        if ref.kind is RefKind.LOCAL_CONCEPT and kg.get_local_concept(ref) is None:
            return  # a missing concept is reported by the existence checks above
        target_language = local_language(ref) if ref.kind is RefKind.LOCAL_CONCEPT else None
        if not concept_pair_allowed(language, ref, target_language):
            g.fail("LANGUAGE_PAIR_NOT_ALLOWED", D.REJECTED, role=role, information_language=language,
                   concept=ref.key(), concept_language=target_language)

    a = p.action
    if a in (A.LINK, A.ENRICH_LEXICAL, A.ENRICH_DESCRIPTION):
        check(p.target_ref, "TARGET", str(pl["language"]))
    elif a is A.ENRICH_CLAIM:
        check(Ref.model_validate(pl["subject_ref"]), "CLAIM_SUBJECT", str(pl["language"]))
        check(Ref.model_validate(pl["object_ref"]), "CLAIM_OBJECT", str(pl["language"]))
        if source_language is not None and str(pl["language"]) != source_language:
            g.fail("INFORMATION_LANGUAGE_MISMATCH", D.REJECTED, payload=pl["language"], source=source_language)
    elif a is A.CREATE_PROVISIONAL:
        if scope_language(pl["language"]) is None:
            # Local concepts are created from vi or zh sources only; EN is the MeSH side.
            g.fail("LOCAL_CONCEPT_LANGUAGE_NOT_ALLOWED", D.REJECTED, language=pl["language"])
        elif source_language is not None and str(pl["language"]) != source_language:
            g.fail("INFORMATION_LANGUAGE_MISMATCH", D.REJECTED, payload=pl["language"], source=source_language)
    elif a is A.LINK_RELATION:
        source = Ref.model_validate(pl["source_ref"])
        source_lang = local_language(source)
        if source_lang is not None:
            check(source, "RELATION_SOURCE", source_language)
            check(p.target_ref, "TARGET", source_lang)
    elif a is A.MERGE_LOCAL:
        survivor, merged = Ref.model_validate(pl["survivor_ref"]), Ref.model_validate(pl["merged_ref"])
        s_lang, m_lang = local_language(survivor), local_language(merged)
        if s_lang is not None and m_lang is not None and not local_pair_allowed(s_lang, m_lang):
            g.fail("MERGE_ACROSS_LANGUAGES", D.REJECTED, survivor_language=s_lang, merged_language=m_lang)
    elif a is A.ATTACH_EVIDENCE:
        entity = Ref.model_validate(pl["entity_ref"])
        if entity.kind is RefKind.LOCAL_CONCEPT:
            check(entity, "ENTITY", source_language)
            return
        obj = kg.information_object(entity)
        if obj is None:
            return
        if obj.kind in ("ALIAS", "DESCRIPTION"):
            # Text-bearing objects are monolingual: new evidence must be in the same language.
            if obj.language is not None and source_language is not None and obj.language.value != source_language:
                g.fail("LANGUAGE_PAIR_NOT_ALLOWED", D.REJECTED, role="ENTITY", information_language=source_language,
                       entity=entity.key(), entity_language=obj.language.value)
        else:
            # A claim about MeSH concepts may gain evidence from both languages (each via EN); a local
            # endpoint binds the claim to that concept's language.
            for ref in obj.concept_refs:
                check(ref, "CLAIM_ENDPOINT", source_language)


def _link_relation(g: _Gate, ctx: GateContext) -> None:
    """Paper §2: broader/narrower/related matches permit only typed relations between DISTINCT
    concepts. The relation must be the one the stored alignment produced, from the mention's own
    (deterministic provisional) concept to the aligned target."""
    p, inp, pl = ctx.proposal, ctx.inputs, ctx.proposal.payload
    source = Ref.model_validate(pl["source_ref"])
    _concept(g, ctx, source, "RELATION_SOURCE")
    _concept(g, ctx, p.target_ref, "TARGET")
    if source.kind is not RefKind.LOCAL_CONCEPT:
        g.fail("RELATION_SOURCE_NOT_LOCAL", D.REJECTED)
    if ctx.resolve(source) == ctx.resolve(p.target_ref):
        g.fail("RELATION_BETWEEN_SAME_CONCEPT", D.REJECTED)
    if pl["relation"] not in {t.value for t in TYPED_RELATION_MAPPING_TYPES}:
        g.fail("RELATION_TYPE_NOT_ALLOWED", D.REJECTED, relation=pl["relation"])
    a, m = inp.alignment, inp.mention
    if a is None or a.alignment_run_id != pl["basis_alignment_run_id"]:
        g.fail("ALIGNMENT_NOT_FOUND", D.REJECTED, alignment_run_id=pl["basis_alignment_run_id"])
        return
    if a.mention_id != p.subject_ref.id:
        g.fail("ALIGNMENT_SUBJECT_MISMATCH", D.REJECTED)
    if a.mesh_snapshot_id != p.mesh_snapshot_id:
        g.fail("ALIGNMENT_SNAPSHOT_MISMATCH", D.REJECTED)
    if a.mapping_type.value != pl["relation"] or a.target_ref != p.target_ref:
        # Never stronger, weaker or elsewhere than what the adjudicator decided.
        g.fail("MAPPING_NOT_SUPPORTED_BY_ALIGNMENT", D.REJECTED, alignment=a.mapping_type.value)
    if m is not None and inp.extraction is not None and source.id != _provisional_id(
        m.surface, inp.extraction.language, m.entity_type
    ) and not _agent_identity(p, source):
        g.fail("RELATION_SOURCE_NOT_MENTION_CONCEPT", D.REJECTED)


def _agent_identity(p: UpdateProposal, ref: Ref | None) -> bool:
    """The Module 4 agent identified the mention with this LOCAL concept (SAME_AS). Such proposals
    carry MODEL_ONLY_EQUIVALENCE, which V5 turns into mandatory human review."""
    return (
        ref is not None
        and ref.kind is RefKind.LOCAL_CONCEPT
        and ReviewFlag.MODEL_ONLY_EQUIVALENCE in p.review_flags
        and p.decision_trace.features.get("agent_concept") == ref.key()
    )


def _alignment_supports_link(g: _Gate, ctx: GateContext) -> None:
    """The proposal may not claim a stronger mapping than the alignment produced."""
    p, inp = ctx.proposal, ctx.inputs
    a = inp.alignment
    if a is None:
        g.fail("ALIGNMENT_NOT_FOUND", D.REJECTED, alignment_run_id=p.alignment_run_id)
        return
    if a.mention_id != p.subject_ref.id:
        g.fail("ALIGNMENT_SUBJECT_MISMATCH", D.REJECTED)
    if a.mesh_snapshot_id != p.mesh_snapshot_id:
        g.fail("ALIGNMENT_SNAPSHOT_MISMATCH", D.REJECTED)
    m = inp.mention
    # Module 4 links a term to the provisional concept that carries the same label; that
    # identity is checkable without trusting the (non-exact) alignment.
    if (
        p.target_ref is not None
        and p.target_ref.kind is RefKind.LOCAL_CONCEPT
        and m is not None
        and inp.extraction is not None
        and p.target_ref.id == _provisional_id(m.surface, inp.extraction.language, m.entity_type)
    ):
        g.details["link_basis"] = "PROVISIONAL_LABEL_IDENTITY"
        return
    if _agent_identity(p, p.target_ref) and a.mapping_type not in RESOLVABLE_MAPPING_TYPES and a.mapping_type not in (
        MappingType.AMBIGUOUS, MappingType.COMPOSITE
    ):
        # Module 4 agent: the mention left to the local layer (NIL / BROADER / NARROWER / RELATED) was
        # identified with an existing or pending LOCAL concept. Not checkable from the alignment; V5
        # always sends it to a human, who is the verification. MeSH targets never get here.
        g.details["link_basis"] = "AGENT_EQUIVALENCE_PENDING_HUMAN"
        return
    if a.mapping_type not in RESOLVABLE_MAPPING_TYPES:
        g.fail("CANDIDATE_MATCH_UPGRADED_TO_EXACT", D.REJECTED, alignment=a.mapping_type.value)
    elif a.mapping_type.value != p.payload["mapping_type"] or a.target_ref != p.target_ref:
        g.fail("MAPPING_NOT_SUPPORTED_BY_ALIGNMENT", D.REJECTED)


# ------------------------------------------------------------------- V4


def v4_semantic(ctx: GateContext, evidence_ok: bool) -> tuple[GateResult, JudgeRecord | None]:
    p, inp, cfg = ctx.proposal, ctx.inputs, ctx.config
    if p.action not in cfg.semantic_check_actions:
        return _skipped(GateId.V4_SEMANTIC, "NOT_APPLICABLE"), None
    if not evidence_ok:
        return _skipped(GateId.V4_SEMANTIC, "EVIDENCE_NOT_VERIFIED"), None
    request = _judge_request(ctx)
    if request is None:
        return _skipped(GateId.V4_SEMANTIC, "STATEMENT_UNAVAILABLE"), None

    g = _Gate(GateId.V4_SEMANTIC)
    record = ctx.judge.judge(request)
    disposition = cfg.judge_dispositions[record.verdict]
    if record.verdict is not JudgeVerdict.SUPPORTS:
        code = f"JUDGE_{record.verdict.value}"
        if record.verdict in (JudgeVerdict.REFUTES, JudgeVerdict.INSUFFICIENT):
            g.fail(code, disposition, cited=record.cited_evidence_ids)
        else:
            g.warn(code, disposition, error_code=record.error_code)
    elif disposition is not None:
        g.warn("JUDGE_SUPPORTS_BUT_POLICY_BLOCKS", disposition)
    if request.item_kind == "CLAIM" and record.qualifiers_complete is False:
        g.warn("QUALIFIERS_INCOMPLETE", cfg.missing_qualifiers_disposition, missing=record.missing_conditions)
    extractor_model = inp.extraction.model_metadata.model_id if inp.extraction else None
    if record.model_id and record.model_id == extractor_model:
        # §8.5: prefer a judge separate from the extractor; recorded, not blocking.
        g.warn("JUDGE_SAME_MODEL_AS_EXTRACTOR")
    return g.result(), record


def _judge_request(ctx: GateContext) -> JudgeRequest | None:
    p, inp = ctx.proposal, ctx.inputs
    if inp.extraction is None:
        return None
    quotes = [
        EvidenceQuote(evidence_span_id=e, text=inp.evidence[e].quote or "")
        for e in sorted(p.evidence_ids)
        if inp.evidence.get(e) and inp.evidence[e].quote is not None
    ]
    if not quotes:
        return None
    if p.action is A.ENRICH_DESCRIPTION:
        d = inp.description
        m = inp.mention_by_id(d.subject_mention_id) if d else None
        statement = {"subject": m.surface if m else None, "description": p.payload["text"]}
        kind = "DESCRIPTION"
    else:
        c = inp.claim
        s = inp.mention_by_id(c.subject_mention_id) if c else None
        o = inp.mention_by_id(c.object_mention_id) if c else None
        statement = {
            "subject": s.surface if s else None,
            "predicate": p.payload["predicate"],
            "object": o.surface if o else None,
            "polarity": p.payload["polarity"],
            "modality": p.payload.get("modality"),
            "statement_kind": p.payload.get("statement_kind"),
            "qualifiers": [
                {k: q[k] for k in ("type", "value_text", "applies_to")} for q in p.payload.get("qualifiers", [])
            ],
        }
        kind = "CLAIM"
    return JudgeRequest(item_kind=kind, language=Language(inp.extraction.language), statement=statement, evidence=quotes)


judge_request = _judge_request  # ValidationService.prefetch_judgements builds the same request as V4


# ------------------------------------------------------------------- V5


def v5_risk(ctx: GateContext, temporal: TemporalStatus, corroboration: CorroborationStatus) -> tuple[GateResult, RiskLevel]:
    g = _Gate(GateId.V5_RISK)
    p, cfg = ctx.proposal, ctx.config
    levels = [cfg.base_risk[p.action], p.risk_hint]
    levels += [cfg.flag_risk[f] for f in p.review_flags if f in cfg.flag_risk]
    high_risk_claim = p.action is A.ENRICH_CLAIM and (
        p.payload["predicate"] in cfg.high_risk_predicates
        or p.payload.get("statement_kind") in cfg.high_risk_statement_kinds
    )
    if high_risk_claim:
        levels.append(RiskLevel.HIGH)
    if corroboration is CorroborationStatus.CONFLICTING:
        levels.append(RiskLevel.HIGH)
    if temporal in (TemporalStatus.SUPERSEDED, TemporalStatus.RETRACTED_BY_SOURCE):
        levels.append(RiskLevel.HIGH)  # §15.3: corrected/retracted content
    risk = cfg.max_risk(*levels)
    g.details["risk_level"] = risk.value

    # Mandatory review (§8.4 / §16.3 require_human_review_for), not configurable away.
    if p.action is A.MERGE_LOCAL:
        g.warn("MANDATORY_REVIEW_MERGE_LOCAL", D.PENDING_REVIEW)
    if high_risk_claim:
        g.warn("MANDATORY_REVIEW_HIGH_RISK_CLAIM", D.PENDING_REVIEW, predicate=p.payload["predicate"])
    if ReviewFlag.MODEL_ONLY_EQUIVALENCE in p.review_flags:
        # Concept identity rests on the Module 4 agent's judgement alone (as Module 3's
        # review_model_only_equivalence): a human confirms it. Not configurable away.
        g.warn("MANDATORY_REVIEW_MODEL_ONLY_EQUIVALENCE", D.PENDING_REVIEW)
    for flag in sorted(set(p.review_flags) & set(cfg.review_flags)):
        g.warn(f"FLAG_{flag}", D.PENDING_REVIEW)
    if risk is RiskLevel.HIGH:
        g.warn("HIGH_RISK", D.PENDING_REVIEW)
    # Auto-accept eligibility (§8.4).
    if not cfg.enable_auto_accept:
        g.warn("AUTO_ACCEPT_DISABLED", D.PENDING_REVIEW)
    if p.action not in cfg.auto_accept_actions:
        g.warn("ACTION_REQUIRES_REVIEW", D.PENDING_REVIEW)
    if RISK_ORDER[risk] > RISK_ORDER[cfg.auto_accept_max_risk]:
        g.warn("RISK_ABOVE_AUTO_ACCEPT", D.PENDING_REVIEW)
    return g.result(), risk


# ------------------------------------------------------------------- V6


def v6_graph_integrity(ctx: GateContext) -> tuple[GateResult, CorroborationStatus]:
    g = _Gate(GateId.V6_GRAPH_INTEGRITY)
    p, inp, kg, pl = ctx.proposal, ctx.inputs, ctx.kg, ctx.proposal.payload

    if p.mesh_snapshot_id != kg.mesh_snapshot_id:
        g.fail("MESH_SNAPSHOT_MISMATCH", D.REJECTED, proposal=p.mesh_snapshot_id, kg=kg.mesh_snapshot_id)
    if kg.revision > p.kg_revision_at_decision:
        # Checks below run on the newer snapshot (§13.3: re-check, never apply blindly).
        g.warn("KG_ADVANCED_SINCE_DECISION", decided_at=p.kg_revision_at_decision, validated_at=kg.revision)

    if p.action is A.ENRICH_LEXICAL and p.target_ref is not None:
        lang = Language(pl["language"])
        if p.target_ref.kind is RefKind.MESH_RECORD and kg.official_term_exists(p.target_ref, pl["surface_norm"], lang):
            g.fail("ALREADY_OFFICIAL_MESH_TERM", D.REJECTED)
        if any(p.target_ref in t.denotes for t in kg.find_lexical_terms(pl["surface_norm"], lang)):
            g.fail("DUPLICATE_IN_KG", D.REJECTED)
    elif p.action is A.LINK and p.target_ref is not None:
        terms = kg.find_lexical_terms(pl["surface_norm"], Language(pl["language"]))
        if any(t.term_id == pl["term_id"] and p.target_ref in t.denotes for t in terms):
            g.fail("DUPLICATE_IN_KG", D.REJECTED)
    elif p.action is A.LINK_RELATION and p.target_ref is not None:
        source, target = ctx.resolve(Ref.model_validate(pl["source_ref"])), ctx.resolve(p.target_ref)
        if source is not None and any(
            r.relation == pl["relation"] and r.target_ref == target for r in kg.find_concept_relations(source)
        ):
            g.fail("DUPLICATE_IN_KG", D.REJECTED)
    elif p.action is A.ENRICH_DESCRIPTION and p.target_ref is not None:
        if any(
            d.content_hash == pl["content_hash"] and d.description_type == pl["description_type"]
            for d in kg.find_descriptions(ctx.resolve(p.target_ref), Language(pl["language"]))
        ):
            g.fail("DUPLICATE_IN_KG", D.REJECTED)
    elif p.action is A.ENRICH_CLAIM:
        subject = ctx.resolve(Ref.model_validate(pl["subject_ref"]))
        obj = ctx.resolve(Ref.model_validate(pl["object_ref"]))
        known_conflicts = set(pl.get("conflicting_claim_ids", []))
        for claim in kg.find_claims(subject, pl["predicate"], obj):
            if claim.qualifiers_hash != pl["qualifiers_hash"]:
                continue
            if claim.polarity.value == pl["polarity"] and claim.modality != pl.get("modality", "ASSERTED"):
                continue  # same relation stated with another modality: a separate claim
            if claim.polarity.value == pl["polarity"]:
                g.fail("DUPLICATE_IN_KG", D.REJECTED, claim_id=claim.claim_id)
            else:
                code = "CONFLICTS_WITH_KG_CLAIM" if claim.claim_id in known_conflicts else "NEW_CONFLICT_IN_KG"
                g.warn(code, D.PENDING_REVIEW, claim_id=claim.claim_id)
    elif p.action is A.CREATE_PROVISIONAL:
        lc = Ref(kind=RefKind.LOCAL_CONCEPT, id=pl["proposed_local_concept_id"])
        if kg.entity_exists(lc):
            g.fail("DUPLICATE_IN_KG", D.REJECTED, ref=lc.key())
        lookalikes = [
            c.local_concept_id
            for c in kg.find_local_concepts_by_label(pl["label_norm"], Language(pl["language"]))
            if c.local_concept_id != lc.id
        ]
        if lookalikes:
            g.warn("SIMILAR_LOCAL_CONCEPT_EXISTS", D.PENDING_REVIEW, ids=sorted(lookalikes))

    # The same change accepted elsewhere in the ledger since Module 4 decided (§7.4).
    for r in inp.related:
        if r.via == "dedup_key" and r.status in ACCEPTED_LIKE:
            g.fail("DUPLICATE_OF_ACCEPTED_PROPOSAL", D.REJECTED, proposal_id=r.proposal_id)

    corroboration = _corroboration(ctx, g)
    if corroboration is CorroborationStatus.CONFLICTING:
        g.warn("CONFLICTING_EVIDENCE", D.PENDING_REVIEW)
    g.details["corroboration"] = corroboration.value
    return g.result(), corroboration


def _shingles(text: str, size: int) -> frozenset[str]:
    norm = " ".join(text.split()).casefold()
    if len(norm) <= size:
        return frozenset({norm}) if norm else frozenset()
    return frozenset(norm[i : i + size] for i in range(len(norm) - size + 1))


def _near_duplicate(a: str, b: str, cfg: ValidationPolicyConfig) -> bool:
    sa, sb = _shingles(a, cfg.near_duplicate_shingle_size), _shingles(b, cfg.near_duplicate_shingle_size)
    if not sa or not sb:
        return False
    return len(sa & sb) / len(sa | sb) >= cfg.near_duplicate_jaccard


def independent_groups(ctx: GateContext, versions: set[str]) -> list[list[str]]:
    """Paper §2 / §15.2: copied or near-duplicate documents do not count as independent support.

    Two supporting document versions are one source when they are versions of the same document,
    come from the same known source cluster, or their normalized texts are near-duplicates
    (character-shingle Jaccard >= `near_duplicate_jaccard`). Exact copies never even reach this
    point: acquisition keeps one record per content key (orchestration.batching).
    """
    inp, cfg = ctx.inputs, ctx.config
    ordered = sorted(versions)
    parent = {v: v for v in ordered}

    def find(v: str) -> str:
        while parent[v] != v:
            parent[v] = parent[parent[v]]
            v = parent[v]
        return v

    for i, a in enumerate(ordered):
        for b in ordered[i + 1 :]:
            va, vb = inp.versions.get(a), inp.versions.get(b)
            sa, sb = inp.source_for_version(a), inp.source_for_version(b)
            ta, tb = inp.texts.get(a), inp.texts.get(b)
            same = (
                (va is not None and vb is not None and va.document_id == vb.document_id)
                or (sa is not None and sb is not None and sa.source_cluster_id is not None
                    and sa.source_cluster_id == sb.source_cluster_id)
                or (ta is not None and tb is not None and _near_duplicate(ta.text, tb.text, cfg))
            )
            if same:
                parent[find(b)] = find(a)
    groups: dict[str, list[str]] = {}
    for v in ordered:
        groups.setdefault(find(v), []).append(v)
    return sorted(groups.values())


def _corroboration(ctx: GateContext, g: _Gate) -> CorroborationStatus:
    """Independent support across sources (§15.2). Unknown independence stays UNKNOWN (D7)."""
    p, inp = ctx.proposal, ctx.inputs
    stances = {**p.payload.get("evidence_stances", {})}
    if any(s == Stance.REFUTES.value for s in stances.values()) or "NEW_CONFLICT_IN_KG" in g.codes or (
        "CONFLICTS_WITH_KG_CLAIM" in g.codes
    ):
        return CorroborationStatus.CONFLICTING
    blocked = {ProposalStatus.REJECTED, ProposalStatus.REJECTED_BY_HUMAN}
    versions = {p.document_version_id} | {r.document_version_id for r in inp.related if r.status not in blocked}
    groups = independent_groups(ctx, versions)
    g.details["independent_sources"] = groups
    if len(groups) == 1:
        # One document, or several that are copies / one publisher cluster: a single source.
        return CorroborationStatus.SINGLE_SOURCE
    if any((src := inp.source_for_version(v)) is None or src.source_cluster_id is None for v in versions):
        return CorroborationStatus.UNKNOWN
    return CorroborationStatus.CORROBORATED


# --------------------------------------------------------------- run all


def run_gates(ctx: GateContext) -> GateRun:
    p, cfg = ctx.proposal, ctx.config
    v0 = v0_schema(ctx)
    if v0.status is GateStatus.FAIL:
        rest = [_skipped(gid, "SCHEMA_INVALID") for gid in GateId if gid is not GateId.V0_SCHEMA]
        return _finish(ctx, [v0, *rest], TemporalStatus.UNKNOWN, CorroborationStatus.UNKNOWN, False, None,
                       cfg.max_risk(cfg.base_risk[p.action], p.risk_hint))

    v1 = v1_evidence(ctx)
    v2, temporal, source_ok = v2_provenance(ctx)
    if p.action not in MUTATING_ACTIONS:
        rest = [_skipped(gid, "NON_MUTATING_ACTION") for gid in (GateId.V3_ONTOLOGY, GateId.V4_SEMANTIC,
                                                                 GateId.V5_RISK, GateId.V6_GRAPH_INTEGRITY)]
        return _finish(ctx, [v0, v1, v2, *rest], temporal, CorroborationStatus.UNKNOWN, source_ok, None,
                       cfg.max_risk(cfg.base_risk[p.action], p.risk_hint))

    v3 = v3_ontology(ctx)
    if cfg.gate_profile == "STRUCTURAL_ONLY_ABLATION":
        v4, judge = _skipped(GateId.V4_SEMANTIC, "ABLATION_STRUCTURAL_ONLY"), None
    else:
        v4, judge = v4_semantic(ctx, evidence_ok=v1.status is not GateStatus.FAIL)
    v6, corroboration = v6_graph_integrity(ctx)
    v5, risk = v5_risk(ctx, temporal, corroboration)
    gates = [v0, v1, v2, v3, v4, v5, v6]
    if cfg.gate_profile == "STRUCTURAL_ONLY_ABLATION":
        gates = _structural_only(gates)
    return _finish(ctx, gates, temporal, corroboration, source_ok, judge, risk)


# V2 failures that are about traceability (anchor -> document version -> source), not reliability.
_STRUCTURAL_V2_CODES = frozenset({"EVIDENCE_FROM_OTHER_DOCUMENT_VERSION", "DOCUMENT_VERSION_NOT_FOUND",
                                  "SOURCE_NOT_REGISTERED"})


def _structural_only(gates: list[GateResult]) -> list[GateResult]:
    """Paper ablation "w/o validation (structural checks retained)".

    Kept: schema (V0), anchor validity (V1), provenance traceability (V2 structural codes), ontology
    constraints (V3) and graph-integrity rejections (V6: duplicates, snapshot). Dropped: source
    reliability and temporal validity (rest of V2), the semantic judge (V4), risk/human review (V5),
    corroboration/conflict review (V6 PENDING_REVIEW). What is dropped stays recorded, without effect.
    """
    out = []
    for g in gates:
        if g.gate is GateId.V5_RISK:
            out.append(g.model_copy(update={"status": GateStatus.SKIPPED, "disposition": None,
                                            "codes": ["ABLATION_STRUCTURAL_ONLY", *g.codes]}))
        elif g.gate is GateId.V2_PROVENANCE:
            keep = D.REJECTED if set(g.codes) & _STRUCTURAL_V2_CODES else None
            out.append(g.model_copy(update={"disposition": keep}))
        elif g.gate is GateId.V6_GRAPH_INTEGRITY:
            out.append(g.model_copy(update={"disposition": D.REJECTED if g.disposition is D.REJECTED else None}))
        else:
            out.append(g)
    return out


def _finish(
    ctx: GateContext,
    gates: list[GateResult],
    temporal: TemporalStatus,
    corroboration: CorroborationStatus,
    source_ok: bool,
    judge: JudgeRecord | None,
    risk: RiskLevel,
) -> GateRun:
    p = ctx.proposal
    by_id = {g.gate: g for g in gates}
    mutating = p.action in MUTATING_ACTIONS

    if mutating:
        decision = D.ACCEPTED
        for g in gates:
            decision = _worse(decision, g.disposition) or decision
    else:
        # Non-mutating proposals keep Module 4's outcome unless their evidence/provenance is broken.
        broken = any(g.disposition is D.REJECTED for g in gates)
        decision = D.REJECTED if broken else _NON_MUTATING_DECISION[p.action]

    reasons = [c for g in gates if g.disposition is decision for c in g.codes] if decision is not D.ACCEPTED else []
    if not mutating and not reasons:
        reasons = [f"ENRICHMENT_{p.action.value}", *p.decision_trace.reason_codes]
    review_reasons = (
        [c for g in gates if g.disposition is D.PENDING_REVIEW for c in g.codes]
        if decision is D.PENDING_REVIEW
        else []
    )
    if decision is D.PENDING_REVIEW and not review_reasons:
        review_reasons = list(reasons)

    v1, v3 = by_id[GateId.V1_EVIDENCE_SPAN], by_id[GateId.V3_ONTOLOGY]
    verdict = judge.verdict if judge else None
    if not mutating or by_id[GateId.V0_SCHEMA].status is GateStatus.FAIL:
        semantic: SemanticConsistency = "NOT_EVALUATED"
    elif v3.status is GateStatus.FAIL or verdict in (JudgeVerdict.REFUTES, JudgeVerdict.INSUFFICIENT):
        semantic = "FAIL"
    elif verdict in (JudgeVerdict.ABSTAIN, JudgeVerdict.ERROR) or (judge and judge.qualifiers_complete is False):
        semantic = "UNCERTAIN"
    else:
        semantic = "PASS"
    grounded = v1.status in (GateStatus.PASS, GateStatus.WARN) and verdict not in (
        JudgeVerdict.REFUTES,
        JudgeVerdict.INSUFFICIENT,
    )
    return GateRun(
        gates=gates,
        decision=decision,
        reasons=list(dict.fromkeys(reasons)),
        review_reasons=list(dict.fromkeys(review_reasons)),
        risk_level=risk,
        temporal_status=temporal,
        corroboration=corroboration,
        source_policy_passed=source_ok,
        semantic_consistency=semantic,
        evidence_grounded=grounded,
        judge=judge,
    )
