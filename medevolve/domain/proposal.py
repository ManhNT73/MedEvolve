"""UpdateProposal contract (§11.4) — the output of Module 4, input of modules 5 and 6.

One proposal = one atomic, verifiable, reversible change (§7.1). The payload is
typed per action so Module 6 can build patches without guessing.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from medevolve.domain.enums import (
    MUTATING_ACTIONS,
    CandidateRelation,
    Language,
    MappingType,
    Polarity,
    ProposalStatus,
    RefKind,
    RiskLevel,
    Stance,
    UpdateAction,
    change_type_of,
)
from medevolve.domain.policies import assert_no_official_mesh_mutation
from medevolve.domain.refs import Ref
from medevolve.domain.schemas import SCHEMA_VERSION, SHA256_PATTERN, ContractModel
from medevolve.extraction.models import Modality, QualifierType, StatementKind

Origin = Literal["MEDEVOLVE"]


class CandidateMapping(ContractModel):
    target_uri: str
    semantic_relation: CandidateRelation
    retrieval_score: float | None = None
    method: str


# ------------------------------------------------------------------ payloads


class EnrichLexicalPayload(ContractModel):
    """Create a local LexicalTerm and a DENOTES edge to the target (§9.5 LINK/ENRICH_LEXICAL)."""

    surface: str
    surface_norm: str
    language: Language
    term_type: str
    mapping_type: MappingType
    origin: Origin = "MEDEVOLVE"


class LinkPayload(ContractModel):
    """Add a DENOTES edge from an *existing* LexicalTerm to the target."""

    term_id: str
    surface: str
    surface_norm: str
    language: Language
    mapping_type: MappingType
    existing_denotations: list[Ref] = Field(default_factory=list)
    origin: Origin = "MEDEVOLVE"


class LinkRelationPayload(ContractModel):
    """Typed relation `source_ref -[relation]-> target_ref` between two distinct concepts (paper §2).

    Comes from a BROADER/NARROWER/RELATED alignment: `relation` reads "the source concept (the
    mention's own, usually provisional, concept) is BROADER than / NARROWER than / RELATED to the
    aligned target". It is never an identity (DENOTES) link and never merges the two concepts.
    """

    source_ref: Ref
    relation: Literal["BROADER", "NARROWER", "RELATED"]
    basis_alignment_run_id: str
    retrieval_score: float | None = None
    origin: Origin = "MEDEVOLVE"

    @model_validator(mode="after")
    def _source_is_local(self) -> LinkRelationPayload:
        if self.source_ref.kind is not RefKind.LOCAL_CONCEPT:
            # Official MeSH content is read-only: the relation is a fact of the local layer about a
            # local concept, so it must hang off a local concept.
            raise ValueError("LINK_RELATION source must be a local concept")
        return self


class EnrichDescriptionPayload(ContractModel):
    """New local Description DESCRIBES target. Never touches MeSH scope notes."""

    text: str
    content_hash: str = Field(pattern=SHA256_PATTERN)
    language: Language
    description_type: str
    origin: Origin = "MEDEVOLVE"


class ClaimQualifier(ContractModel):
    """A condition of the claim exactly as Module 2 extracted it (source language, raw text)."""

    type: QualifierType
    value_text: str = Field(min_length=1)
    applies_to: Literal["CLAIM", "SUBJECT", "OBJECT"]
    evidence_ids: list[str] = Field(min_length=1)


class EnrichClaimPayload(ContractModel):
    """New claim information object about `subject_ref` (local-layer-design.md §2): the conditions
    of the source statement (polarity, modality, qualifiers) are kept, never dropped."""

    subject_ref: Ref
    predicate: str
    object_ref: Ref
    polarity: Polarity
    # How the source states it (Module 2 assertion): part of the claim's identity, never dropped.
    modality: Modality
    statement_kind: StatementKind
    author_stance: Literal["ASSERTS", "REFUTES", "NEUTRAL"]
    attribution: str
    qualifiers: list[ClaimQualifier] = Field(default_factory=list)
    qualifiers_hash: str = Field(pattern=SHA256_PATTERN)
    epistemic_status: Literal["SOURCE_REPORTED"] = "SOURCE_REPORTED"
    evidence_stances: dict[str, Stance] = Field(default_factory=dict)
    # Same S/P/O, different qualifiers: kept separate, linked POTENTIALLY_RELATED (§14.3).
    related_claim_ids: list[str] = Field(default_factory=list)
    # Same S/P/O and qualifiers, different polarity: POTENTIALLY_CONFLICTING (§14.3).
    conflicting_claim_ids: list[str] = Field(default_factory=list)
    # Language of the source statement: every local concept the claim references must share it
    # (VI–VI / ZH–ZH); MeSH concepts are reachable from both (VI–EN / ZH–EN).
    language: Language
    origin: Origin = "MEDEVOLVE"


class CreateProvisionalPayload(ContractModel):
    """New LocalConcept(status=PROVISIONAL) in the MeSH-compatible local record structure
    (Record -> Concepts[] -> Terms[], local-layer-design.md §3) + its label term. Candidate mappings
    stay unconfirmed; only MeSH concepts or local concepts of the same language are kept."""

    proposed_local_concept_id: str = Field(pattern=r"^MEDE:LC:[0-9a-f-]{36}$")
    preferred_label: str
    label_norm: str
    language: Language
    entity_type: str
    initial_status: Literal["PROVISIONAL"] = "PROVISIONAL"
    source_mapping_type: MappingType
    candidate_mappings: list[CandidateMapping] = Field(default_factory=list)
    origin: Origin = "MEDEVOLVE"


class MergeLocalPayload(ContractModel):
    survivor_ref: Ref
    merged_ref: Ref
    basis_alignment_run_id: str
    semantic_relation: CandidateRelation
    origin: Origin = "MEDEVOLVE"


class AttachEvidencePayload(ContractModel):
    """Duplicate content with new evidence: only add evidence (§7.4)."""

    entity_ref: Ref
    new_evidence_ids: list[str] = Field(min_length=1)
    evidence_stances: dict[str, Stance] = Field(default_factory=dict)


class NonMutatingPayload(ContractModel):
    """VERIFY_MORE / HUMAN_REVIEW / REJECT / NO_OP: recorded in the ledger, no KG change."""

    item_kind: Literal["MENTION", "DESCRIPTION", "CLAIM"]
    reason_detail: str
    # What the change would be once resolved (for reviewers / later re-decision).
    candidate_change: dict[str, Any] | None = None
    candidate_mappings: list[CandidateMapping] = Field(default_factory=list)
    existing_entity_ref: Ref | None = None
    # NO_OP because an identical change is already pending in the ledger.
    duplicate_of_proposal_id: str | None = None
    # Evidence not yet on the duplicate; Module 6 should gather these on apply.
    additional_evidence_ids: list[str] = Field(default_factory=list)


PAYLOAD_MODELS: dict[UpdateAction, type[ContractModel]] = {
    UpdateAction.LINK: LinkPayload,
    UpdateAction.LINK_RELATION: LinkRelationPayload,
    UpdateAction.ENRICH_LEXICAL: EnrichLexicalPayload,
    UpdateAction.ENRICH_DESCRIPTION: EnrichDescriptionPayload,
    UpdateAction.ENRICH_CLAIM: EnrichClaimPayload,
    UpdateAction.CREATE_PROVISIONAL: CreateProvisionalPayload,
    UpdateAction.MERGE_LOCAL: MergeLocalPayload,
    UpdateAction.ATTACH_EVIDENCE: AttachEvidencePayload,
    UpdateAction.VERIFY_MORE: NonMutatingPayload,
    UpdateAction.HUMAN_REVIEW: NonMutatingPayload,
    UpdateAction.REJECT: NonMutatingPayload,
    UpdateAction.NO_OP: NonMutatingPayload,
}


# ------------------------------------------------------------------ proposal


class DecisionTrace(ContractModel):
    """Why this action was chosen + features logged for policy comparison (§7.3).

    Short codes only — no model chain-of-thought.
    """

    rule_id: str
    reason_codes: list[str] = Field(default_factory=list)
    features: dict[str, Any] = Field(default_factory=dict)


class ProposalModelMetadata(ContractModel):
    policy_name: str
    policy_version: str
    config_hash: str = Field(pattern=SHA256_PATTERN)
    model_id: str | None = None
    prompt_version: str | None = None


class UpdateProposal(ContractModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    proposal_id: str
    idempotency_key: str = Field(pattern=SHA256_PATTERN)
    # [ĐỀ XUẤT] identity of the *decision* (input item + evidence + policy); replays return
    # the stored proposals instead of re-deciding.
    decision_key: str = Field(pattern=SHA256_PATTERN)
    # [ĐỀ XUẤT] semantic dedup key (§7.4); set only for KG-mutating actions.
    dedup_key: str | None = Field(default=None, pattern=SHA256_PATTERN)
    action: UpdateAction
    subject_ref: Ref
    target_ref: Ref | None = None
    payload: dict[str, Any]
    evidence_ids: list[str] = Field(default_factory=list)
    document_version_id: str
    extraction_run_id: str
    alignment_run_id: str | None = None
    kg_revision_at_decision: int = Field(ge=0)
    mesh_snapshot_id: str
    status: ProposalStatus = ProposalStatus.READY_FOR_VALIDATION
    # [ĐỀ XUẤT] proposals that introduce a concept this one references (paper §2: dependency order).
    # A KG-changing proposal is validated only once all of them are APPLIED; while one is deferred,
    # this one is blocked (not rejected). A VERIFY_MORE records what it waits for.
    depends_on: list[str] = Field(default_factory=list)
    # [ĐỀ XUẤT] earlier VERIFY_MORE proposals of the same item replaced by this decision.
    supersedes: list[str] = Field(default_factory=list)
    # Hint only; Module 5 owns the final risk_level (§8, §15.3).
    risk_hint: RiskLevel
    review_flags: list[str] = Field(default_factory=list)
    decision_trace: DecisionTrace
    model_metadata: ProposalModelMetadata

    @model_validator(mode="after")
    def _payload_matches_action(self) -> UpdateProposal:
        PAYLOAD_MODELS[self.action].model_validate(self.payload)
        if self.action in MUTATING_ACTIONS and not self.evidence_ids:
            raise ValueError(f"{self.action} proposal must cite evidence")
        assert_no_official_mesh_mutation(self.action, self.target_ref, self.payload)
        return self

    @property
    def mutates_kg(self) -> bool:
        return self.action in MUTATING_ACTIONS

    @property
    def change_type(self):
        """Paper change type (LINK / ENRICH / CREATE / MERGE); None for non-mutating outcomes."""
        entity = self.payload.get("entity_ref") if self.action is UpdateAction.ATTACH_EVIDENCE else None
        return change_type_of(self.action, RefKind(entity["kind"]) if entity else None)

    @property
    def output_group(self):
        """local-layer-design.md: information object (alias/description/claim) or local concept graph
        (new concept, relation, merge); None for non-mutating outcomes."""
        from medevolve.domain.local_layer import output_group_of

        entity = self.payload.get("entity_ref") if self.action is UpdateAction.ATTACH_EVIDENCE else None
        return output_group_of(self.action, RefKind(entity["kind"]) if entity else None)

    @property
    def anchors(self) -> list[str]:
        """pi(p) of the paper: the anchors (evidence spans) of the supporting assertions.

        Module 4 copies the evidence of every assertion the proposal rests on into `evidence_ids`,
        so pi(p) is exactly that set; each id names one (record, [b, e)) span of Module 2.
        """
        return list(self.evidence_ids)

    def typed_payload(self) -> BaseModel:
        return PAYLOAD_MODELS[self.action].model_validate(self.payload)
