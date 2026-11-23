"""Upstream contracts consumed by Module 4: ExtractionResult (§11.2), AlignmentResult (§11.3).

These models are the agreement with the owners of modules 2 and 3. They are
strict (`extra="forbid"`, pinned `schema_version`) on purpose: contract drift
must fail loudly at the boundary instead of leaking half-understood data into
proposals. Fields marked [ĐỀ XUẤT] are additions not present in the spec example
and must be confirmed with the upstream teams.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.domain.enums import (
    RESOLVABLE_MAPPING_TYPES,
    AdjudicationCertainty,
    AlignmentStatus,
    CandidateRelation,
    ClaimExtractionStatus,
    Language,
    MappingType,
    Polarity,
    Stance,
)
from medevolve.domain.refs import Ref, concept_ref_from_uri

SCHEMA_VERSION = "1.0"
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_span(start: int, end: int, what: str) -> None:
    if end <= start:
        raise ValueError(f"{what}: end_char ({end}) must be > start_char ({start})")


def _unique(ids: list[str], what: str) -> None:
    seen: set[str] = set()
    dupes = {i for i in ids if i in seen or seen.add(i)}
    if dupes:
        raise ValueError(f"duplicate {what}: {sorted(dupes)}")


# ---------------------------------------------------------------- Extraction


class EvidenceSpan(ContractModel):
    """Offsets are Unicode code points in the chunk's normalized text (§11.2)."""

    evidence_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)
    text_hash: str = Field(pattern=SHA256_PATTERN)
    stance: Stance = Stance.SUPPORTS

    @model_validator(mode="after")
    def _span(self) -> EvidenceSpan:
        _check_span(self.start_char, self.end_char, f"evidence {self.evidence_id}")
        return self


class Mention(ContractModel):
    mention_id: str = Field(min_length=1)
    surface: str = Field(min_length=1)
    entity_type: str = Field(min_length=1)
    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)
    evidence_id: str = Field(min_length=1)
    # [ĐỀ XUẤT] e.g. ABBREVIATION / LOCAL_TERM; feeds the lexical dedup key (§7.4).
    term_type: str | None = None

    @model_validator(mode="after")
    def _span(self) -> Mention:
        _check_span(self.start_char, self.end_char, f"mention {self.mention_id}")
        return self


class DescriptionCandidate(ContractModel):
    description_candidate_id: str = Field(min_length=1)
    subject_mention_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    language: Language
    # Empty list is allowed by the contract; Module 4 records it as REJECT/UNSUPPORTED.
    evidence_ids: list[str] = Field(default_factory=list)
    # [ĐỀ XUẤT] part of the description dedup key (§7.4); defaults from policy config.
    description_type: str | None = None


class ClaimCandidate(ContractModel):
    """`(subject, predicate, object, polarity, qualifiers, evidence_refs)` (§5.3)."""

    claim_candidate_id: str = Field(min_length=1)
    subject_mention_id: str = Field(min_length=1)
    predicate: str = Field(min_length=1)
    object_mention_id: str = Field(min_length=1)
    polarity: Polarity = Polarity.POSITIVE
    qualifiers: dict[str, str] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    extraction_status: ClaimExtractionStatus = ClaimExtractionStatus.SUPPORTED


class ExtractionModelMetadata(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    model_id: str
    prompt_version: str
    schema_version: str


class ExtractionResult(ContractModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    extraction_run_id: str = Field(min_length=1)
    document_version_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    language: Language
    mentions: list[Mention] = Field(default_factory=list)
    descriptions: list[DescriptionCandidate] = Field(default_factory=list)
    claims: list[ClaimCandidate] = Field(default_factory=list)
    evidence_spans: list[EvidenceSpan] = Field(default_factory=list)
    model_metadata: ExtractionModelMetadata

    @model_validator(mode="after")
    def _referential_integrity(self) -> ExtractionResult:
        span_ids = [s.evidence_id for s in self.evidence_spans]
        mention_ids = [m.mention_id for m in self.mentions]
        _unique(span_ids, "evidence_id")
        _unique(mention_ids, "mention_id")
        _unique([d.description_candidate_id for d in self.descriptions], "description_candidate_id")
        _unique([c.claim_candidate_id for c in self.claims], "claim_candidate_id")
        spans, mentions = set(span_ids), set(mention_ids)

        for span in self.evidence_spans:
            if span.chunk_id != self.chunk_id:
                raise ValueError(f"evidence {span.evidence_id} belongs to chunk {span.chunk_id}, not {self.chunk_id}")
        for m in self.mentions:
            if m.evidence_id not in spans:
                raise ValueError(f"mention {m.mention_id} references unknown evidence {m.evidence_id}")
        for d in self.descriptions:
            if d.subject_mention_id not in mentions:
                raise ValueError(f"description {d.description_candidate_id} references unknown mention")
            if missing := set(d.evidence_ids) - spans:
                raise ValueError(f"description {d.description_candidate_id} references unknown evidence {sorted(missing)}")
        for c in self.claims:
            for mid in (c.subject_mention_id, c.object_mention_id):
                if mid not in mentions:
                    raise ValueError(f"claim {c.claim_candidate_id} references unknown mention {mid}")
            if missing := set(c.evidence_ids) - spans:
                raise ValueError(f"claim {c.claim_candidate_id} references unknown evidence {sorted(missing)}")
        return self


# ----------------------------------------------------------------- Alignment


class AlignmentCandidate(ContractModel):
    target_uri: str = Field(min_length=1)
    # Retriever score, NOT a probability of correctness (§11.3, §15.1). Module 3 stores the
    # reciprocal-rank-fusion score of all retrieval methods here; per-method scores are in
    # `method_scores`.
    retrieval_score: float | None = None
    semantic_relation: CandidateRelation = CandidateRelation.UNKNOWN
    # Primary retrieval method (the best-ranked one when several found the candidate).
    method: str = Field(min_length=1)
    # ---- [ĐỀ XUẤT] Module 3 additions; all optional so older producers stay valid.
    # Native record type kept from the source vocabulary (§2.1): DESCRIPTOR / SCR / LOCAL_CONCEPT.
    record_type: str | None = None
    label: str | None = None
    # The indexed surface (term, alias or label) that matched best.
    matched_surface: str | None = None
    methods: list[str] = Field(default_factory=list)
    method_scores: dict[str, float] = Field(default_factory=dict)
    retrieval_rank: int | None = Field(default=None, ge=1)
    # Adjudicator certainty, stored apart from retrieval_score and never summed with it (§6.3).
    adjudication_certainty: AdjudicationCertainty | None = None

    @model_validator(mode="after")
    def _uri(self) -> AlignmentCandidate:
        concept_ref_from_uri(self.target_uri)
        return self

    @property
    def target_ref(self) -> Ref:
        return concept_ref_from_uri(self.target_uri)


class AlignmentResult(ContractModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    alignment_run_id: str = Field(min_length=1)
    mention_id: str = Field(min_length=1)
    mesh_snapshot_id: str = Field(min_length=1)
    kg_revision: int = Field(ge=0)
    mapping_type: MappingType
    selected_target_uri: str | None = None
    candidates: list[AlignmentCandidate] = Field(default_factory=list)
    requires_review: bool = False
    explanation: str = ""
    retrieval_methods: list[str] = Field(default_factory=list)
    model_version: str | None = None
    prompt_version: str | None = None
    # ---- [ĐỀ XUẤT] Module 3 additions (§6.5); optional so older producers stay valid.
    extraction_run_id: str | None = None
    alignment_status: AlignmentStatus = AlignmentStatus.ADJUDICATED
    # Name/version of the adjudicator that produced the verdict (rule baseline or LLM agent).
    adjudicator: str | None = None
    # Stable hash of every input of the decision; alignment_run_id = uuid5(alignment_key).
    alignment_key: str | None = Field(default=None, pattern=SHA256_PATTERN)
    reason_codes: list[str] = Field(default_factory=list)
    uncertainty_notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistency(self) -> AlignmentResult:
        _unique([c.target_uri for c in self.candidates], "candidate target_uri")
        if self.mapping_type in RESOLVABLE_MAPPING_TYPES and self.selected_target_uri is None:
            raise ValueError(f"{self.mapping_type} alignment must have selected_target_uri")
        if self.mapping_type is MappingType.NIL and self.selected_target_uri is not None:
            raise ValueError("NIL alignment must not select a target")
        if self.selected_target_uri is not None:
            concept_ref_from_uri(self.selected_target_uri)
            if self.candidates and self.selected_target_uri not in {c.target_uri for c in self.candidates}:
                raise ValueError("selected_target_uri must be one of the considered candidates")
        return self

    @property
    def target_ref(self) -> Ref | None:
        return concept_ref_from_uri(self.selected_target_uri) if self.selected_target_uri else None
