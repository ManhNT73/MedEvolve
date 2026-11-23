"""Upstream contracts consumed by modules 4–5: ExtractionResult 2.0 (Module 2), AlignmentResult (§11.3).

* Extraction: Module 2 owns the contract (`medevolve.extraction.models`, schema 2.0, document
  level, Unicode code-point offsets into the normalized document text). It is re-exported here so
  downstream modules import one place. The chunk-level 1.0 example of §11.2 is no longer accepted:
  Module 2 §5.4 forbids downgrading 2.0 because it would drop assertion/qualifier structure.
* Alignment: owned by Module 3, strict (`extra="forbid"`, pinned `schema_version`). Fields marked
  [ĐỀ XUẤT] are additions not present in the spec example.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.domain.enums import (
    RESOLVABLE_MAPPING_TYPES,
    AdjudicationCertainty,
    AlignmentStatus,
    CandidateRelation,
    MappingType,
)
from medevolve.domain.refs import Ref, concept_ref_from_uri
from medevolve.extraction.models import (  # noqa: F401  (re-exported contract of Module 2)
    ClaimCandidate,
    DescriptionCandidate,
    EvidenceLink,
    EvidenceSpan,
    ExtractionResult,
    Mention,
    MentionLink,
    Qualifier,
    SourceContext,
)

SCHEMA_VERSION = "1.0"
EXTRACTION_SCHEMA_VERSION = "2.0"
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _unique(ids: list[str], what: str) -> None:
    seen: set[str] = set()
    dupes = {i for i in ids if i in seen or seen.add(i)}
    if dupes:
        raise ValueError(f"duplicate {what}: {sorted(dupes)}")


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
