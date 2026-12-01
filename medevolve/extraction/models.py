"""Draft, export and controller contracts. Export validity is not clinical validity."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, WithJsonSchema, model_validator

from medevolve.ingestion.models import Contract, digest

Identifier = Annotated[str, StringConstraints(min_length=1)]
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Position = Annotated[int, Field(ge=0, strict=True)]
Language = Literal["vi", "zh", "mixed"]
EntityType = Literal["DISEASE_OR_SYNDROME", "SYMPTOM_OR_SIGN", "DRUG_OR_CHEMICAL", "INTERVENTION", "TEST_OR_MEASUREMENT", "ANATOMICAL_STRUCTURE", "PATHOGEN", "POPULATION", "OTHER_MEDICAL"]
Predicate = Literal["HAS_SYMPTOM", "HAS_RISK_FACTOR", "PREVENTION", "TREATMENT_CONTEXT", "CONTRAINDICATION", "ADVERSE_EFFECT", "ASSOCIATION"]
# relation_registry.v1.yaml's set; its JSON schema is part of every profile hash and of every stored
# result's schema_hash, so the published draft/result schemas keep exactly this enum.
V1_PREDICATES: tuple[str, ...] = Predicate.__args__
# Added by relation_registry.v2.yaml (SemRep-aligned, docs/relation-registry-v2.md). A profile only uses
# the predicates of its own registry: `LoadedProfile.draft_schema()` shows the model that enum, and the
# claim gate refuses a predicate outside the registry (RELATION_TYPE_INVALID).
V2_PREDICATES: tuple[str, ...] = ("DIAGNOSES", "CAUSES", "COMPLICATES", "PRECEDES", "OCCURS_IN", "LOCATION_OF", "PART_OF", "PRODUCES")
KnownPredicate = Literal[V1_PREDICATES + V2_PREDICATES]
# What a claim's `predicate` accepts: every known predicate, with the v1 JSON schema (so v1 hashes hold).
ClaimPredicate = Annotated[KnownPredicate, WithJsonSchema({"enum": list(V1_PREDICATES), "type": "string"})]
Polarity = Literal["POSITIVE", "NEGATIVE", "UNDETERMINED"]
Modality = Literal["ASSERTED", "POSSIBLE", "HYPOTHETICAL", "INSUFFICIENT_EVIDENCE", "UNDETERMINED"]
StatementKind = Literal["DESCRIPTIVE", "RECOMMENDATION", "RESEARCH_QUESTION", "REPORTED_CLAIM"]
QualifierType = Literal["POPULATION", "AGE", "SEX", "PREGNANCY", "CONDITION", "SEVERITY", "DOSE", "ROUTE", "FREQUENCY", "DURATION", "TIME", "JURISDICTION", "COMPARATOR", "OUTCOME", "MEASUREMENT"]
RecordStatus = Literal["READY_FOR_ALIGNMENT", "REVIEW_REQUIRED", "REJECTED"]
UnitDisposition = Literal["PENDING", "PASSED", "EMPTY_VALID", "REVIEW_REQUIRED", "BLOCKED_UPSTREAM", "FAILED"]


class SourceRange(Contract):
    start_char: Position
    end_char: Position

    @model_validator(mode="after")
    def ordered(self):
        if self.end_char <= self.start_char:
            raise ValueError("SPAN_BOUNDS_INVALID")
        return self


class EvidenceLocator(Contract):
    artifact_uri: str = Field(pattern=r"^artifact://sha256/[0-9a-f]{64}$")
    type: Literal["XPATH", "JSON_POINTER", "PAGE_BBOX", "TABLE_CELL"]
    value: Identifier
    parser_version: Identifier
    mapping_version: Identifier
    page: int | None = Field(default=None, ge=1)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)

    @model_validator(mode="after")
    def page_bounds(self):
        if self.type == "PAGE_BBOX" and (self.page is None or self.bbox is None):
            raise ValueError("PDF_LOCATOR_INCOMPLETE")
        return self


class UnitSegment(Contract):
    unit_start: Position
    unit_end: Position
    document_start: Position
    document_end: Position
    role: Literal["PRIMARY", "CONTEXT"]
    block_id: Identifier

    @model_validator(mode="after")
    def one_to_one(self):
        if self.unit_end <= self.unit_start or self.document_end <= self.document_start or self.unit_end - self.unit_start != self.document_end - self.document_start:
            raise ValueError("INPUT_MAPPING_INVALID")
        return self


class ExtractionUnit(Contract):
    unit_id: Identifier
    unit_key: Hash
    document_version_id: Identifier
    primary_chunk_id: Identifier
    parent_unit_id: str | None = None
    language: Language
    section_path: list[str]
    text: str
    segments: list[UnitSegment] = Field(min_length=1)
    text_hash: Hash
    obligations: list[Literal["MENTION", "DESCRIPTION", "CLAIM", "ASSERTION", "TABLE"]]
    disposition: UnitDisposition = "PENDING"

    @model_validator(mode="after")
    def mapping(self):
        previous_end = 0
        for segment in self.segments:
            if segment.unit_start < previous_end or segment.unit_end > len(self.text):
                raise ValueError("INPUT_MAPPING_INVALID")
            previous_end = segment.unit_end
        if digest(self.text) != self.text_hash or not any(s.role == "PRIMARY" for s in self.segments):
            raise ValueError("INPUT_MAPPING_INVALID")
        return self


class EvidenceSpan(SourceRange):
    evidence_id: Identifier
    document_version_id: Identifier
    quote: str = Field(min_length=1)
    quote_hash: Hash
    origin_chunk_ids: list[Identifier] = Field(min_length=1)
    block_ids: list[Identifier] = Field(min_length=1)
    raw_locators: list[EvidenceLocator] = Field(min_length=1)
    grounding_status: Literal["EXACT"] = "EXACT"

    @model_validator(mode="after")
    def exact_length_hash(self):
        if len(self.quote) != self.end_char - self.start_char or digest(self.quote) != self.quote_hash:
            raise ValueError("EVIDENCE_HASH_OR_LENGTH_MISMATCH")
        return self


class EvidenceLink(Contract):
    evidence_id: Identifier
    field_path: Identifier
    role: Literal["ARGUMENT", "RELATION_CUE", "NEGATION_CUE", "MODALITY_CUE", "QUALIFIER", "CONTEXT"]
    stance: Literal["SUPPORTS", "REFUTES", "CONTEXT_ONLY"]


class Mention(SourceRange):
    mention_id: Identifier
    surface: str = Field(min_length=1)
    entity_type: EntityType
    language: Language
    origin_chunk_ids: list[Identifier] = Field(min_length=1)
    evidence_ids: list[Identifier] = Field(min_length=1)
    extraction_status: RecordStatus = "READY_FOR_ALIGNMENT"

    @model_validator(mode="after")
    def length(self):
        if len(self.surface) != self.end_char - self.start_char:
            raise ValueError("MENTION_LENGTH_MISMATCH")
        if self.entity_type == "OTHER_MEDICAL" and self.extraction_status == "READY_FOR_ALIGNMENT":
            raise ValueError("OTHER_MEDICAL_REQUIRES_REVIEW")
        return self


class MentionLink(Contract):
    mention_link_id: Identifier
    from_mention_id: Identifier
    link_type: Literal["ABBREVIATION_OF", "COREFERS_TO"]
    to_mention_id: Identifier
    evidence_ids: list[Identifier] = Field(min_length=1)
    extraction_status: RecordStatus = "READY_FOR_ALIGNMENT"


class DescriptionCandidate(Contract):
    description_candidate_id: Identifier
    subject_mention_id: Identifier
    text: str = Field(min_length=1)
    description_type: Literal["DEFINITION", "CHARACTERIZATION"]
    description_mode: Literal["EXTRACTIVE"] = "EXTRACTIVE"
    language: Language
    evidence_links: list[EvidenceLink] = Field(min_length=1)
    extraction_status: RecordStatus = "READY_FOR_ALIGNMENT"


class Qualifier(Contract):
    type: QualifierType
    surface: str = Field(min_length=1)
    value_text: str = Field(min_length=1)
    applies_to: Literal["CLAIM", "SUBJECT", "OBJECT"]
    mention_id: str | None = None
    evidence_ids: list[Identifier] = Field(min_length=1)
    normalization_status: Literal["RAW_ONLY"] = "RAW_ONLY"


class SourceContext(Contract):
    document_version_id: Identifier
    source_id: Identifier
    published_at: str | None = None
    updated_at_source: str | None = None
    attribution: Identifier
    author_stance: Literal["ASSERTS", "REFUTES", "NEUTRAL", "UNRESOLVED"]
    citation_refs: list[str] = Field(default_factory=list)


class ClaimCandidate(Contract):
    claim_candidate_id: Identifier
    subject_mention_id: Identifier
    predicate: ClaimPredicate
    object_mention_id: Identifier
    relation_surface: str | None = None
    polarity: Polarity
    modality: Modality
    statement_kind: StatementKind
    qualifiers: list[Qualifier]
    evidence_links: list[EvidenceLink] = Field(min_length=1)
    source_context: SourceContext
    extraction_status: RecordStatus = "READY_FOR_ALIGNMENT"

    @model_validator(mode="after")
    def uncertain_not_ready(self):
        if self.extraction_status == "READY_FOR_ALIGNMENT" and (self.polarity == "UNDETERMINED" or self.modality == "UNDETERMINED" or self.source_context.author_stance == "UNRESOLVED"):
            raise ValueError("UNRESOLVED_CLAIM_REQUIRES_REVIEW")
        return self


class GateIssue(Contract):
    gate: Literal["G0_INPUT", "G1_SCHEMA", "G2_SPAN", "G3_REFERENCES", "G4_LOCAL_SEMANTICS", "G5_COVERAGE", "G6_COMMIT"]
    code: Identifier
    record_ids: list[str] = Field(default_factory=list)


class GateReport(Contract):
    status: Literal["PASS", "REVIEW", "FAIL"]
    issues: list[GateIssue] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent(self):
        if (self.status == "PASS") != (not self.issues):
            raise ValueError("GATE_REPORT_INCONSISTENT")
        return self


class Coverage(Contract):
    required_units: int = Field(ge=1)
    passed_units: int = Field(ge=0)
    empty_valid_units: int = Field(ge=0)
    unresolved_units: int = Field(ge=0)

    @model_validator(mode="after")
    def counts(self):
        if self.required_units != self.passed_units + self.empty_valid_units + self.unresolved_units:
            raise ValueError("COVERAGE_COUNTS_INVALID")
        return self


class ModelMetadata(Contract):
    provider: Identifier
    model_id: Identifier
    model_revision: Identifier
    prompt_hash: Hash
    examples_hash: Hash
    schema_hash: Hash
    registry_hash: Hash
    parameters: dict[str, str | int | float | bool | None]
    tool_versions: dict[str, str]
    trace_uri: str = Field(pattern=r"^artifact://sha256/[0-9a-f]{64}$")


class ExtractionResult(Contract):
    schema_version: Literal["2.0"] = "2.0"
    extraction_run_id: Identifier
    document_version_id: Identifier
    source_id: Identifier
    language: Language
    input_manifest_hash: Hash
    chunk_manifest_hash: Hash
    extraction_profile_hash: Hash
    offset_unit: Literal["unicode_code_point"] = "unicode_code_point"
    offset_origin: Literal["normalized_document"] = "normalized_document"
    extraction_status: Literal["COMPLETED"] = "COMPLETED"
    epistemic_status: Literal["SOURCE_REPORTED"] = "SOURCE_REPORTED"
    validation_status: Literal["NOT_EVALUATED"] = "NOT_EVALUATED"
    source_currentness: Literal["CURRENT", "SUPERSEDED", "REMOVED"] = "CURRENT"
    mentions: list[Mention]
    mention_links: list[MentionLink]
    descriptions: list[DescriptionCandidate]
    claims: list[ClaimCandidate]
    evidence_spans: list[EvidenceSpan]
    coverage: Coverage
    gate_report: GateReport
    uncertainty_notes: list[str]
    model_metadata: ModelMetadata

    @model_validator(mode="after")
    def references_and_completion(self):
        if self.coverage.unresolved_units or self.gate_report.status != "PASS":
            raise ValueError("RESULT_NOT_COMPLETE")
        ids = []
        for records, field in [(self.mentions, "mention_id"), (self.mention_links, "mention_link_id"), (self.descriptions, "description_candidate_id"), (self.claims, "claim_candidate_id"), (self.evidence_spans, "evidence_id")]:
            ids.extend(getattr(record, field) for record in records)
        if len(set(ids)) != len(ids):
            raise ValueError("DUPLICATE_RECORD_ID")
        mentions = {m.mention_id for m in self.mentions}
        evidence = {e.evidence_id for e in self.evidence_spans}

        def refs(values, available):
            if not set(values).issubset(available):
                raise ValueError("DANGLING_REFERENCE")

        for span in self.evidence_spans:
            if span.document_version_id != self.document_version_id:
                raise ValueError("CROSS_VERSION_REFERENCE")
        for record in [*self.mentions, *self.mention_links, *self.descriptions, *self.claims]:
            if record.extraction_status != "READY_FOR_ALIGNMENT":
                raise ValueError("INELIGIBLE_RECORD_IN_EXPORT")
        for mention in self.mentions:
            refs(mention.evidence_ids, evidence)
        for link in self.mention_links:
            refs([link.from_mention_id, link.to_mention_id], mentions)
            refs(link.evidence_ids, evidence)
            if link.from_mention_id == link.to_mention_id:
                raise ValueError("SELF_MENTION_LINK")
        for description in self.descriptions:
            refs([description.subject_mention_id], mentions)
            refs([e.evidence_id for e in description.evidence_links], evidence)
        for claim in self.claims:
            refs([claim.subject_mention_id, claim.object_mention_id], mentions)
            refs([e.evidence_id for e in claim.evidence_links], evidence)
            if claim.source_context.document_version_id != self.document_version_id or claim.source_context.source_id != self.source_id:
                raise ValueError("CROSS_VERSION_REFERENCE")
            for qualifier in claim.qualifiers:
                refs(qualifier.evidence_ids, evidence)
                if qualifier.mention_id is not None:
                    refs([qualifier.mention_id], mentions)
            for index, qualifier in enumerate(claim.qualifiers):
                if not any(link.field_path == f"qualifiers[{index}]" and link.role == "QUALIFIER" and link.evidence_id in qualifier.evidence_ids for link in claim.evidence_links):
                    raise ValueError("QUALIFIER_EVIDENCE_LINK_MISSING")
        return self


class QuoteHint(Contract):
    quote: str = Field(min_length=1)
    block_id: str | None = None
    left_context: str | None = None
    right_context: str | None = None
    range_id: str | None = None


class DraftMention(Contract):
    mention_id: Identifier
    source: QuoteHint
    entity_type: EntityType
    language: Language


class DraftDescription(Contract):
    description_id: Identifier
    subject_mention_id: Identifier
    source: QuoteHint
    description_type: Literal["DEFINITION", "CHARACTERIZATION"]


class DraftQualifier(Contract):
    type: QualifierType
    source: QuoteHint
    applies_to: Literal["CLAIM", "SUBJECT", "OBJECT"]


class DraftMentionLink(Contract):
    link_id: Identifier
    from_mention_id: Identifier
    link_type: Literal["ABBREVIATION_OF", "COREFERS_TO"]
    to_mention_id: Identifier
    evidence: list[QuoteHint] = Field(min_length=1)


class DraftEvidenceLink(Contract):
    source: QuoteHint
    # Stated in the schema the model sees (a router may drop `response_format`; the schema is then only in
    # the system message). Not an enum: `qualifiers[N]` is open-ended and some upstreams reject `pattern`.
    field_path: Identifier = Field(description="The claim field this quote supports, exactly one of: subject_mention_id, object_mention_id, predicate, polarity, modality, statement_kind, source_context.attribution, source_context.author_stance, qualifiers[N] (N = index in this claim's qualifiers). Never claims[i], relation_surface or any other name.")
    role: Literal["ARGUMENT", "RELATION_CUE", "NEGATION_CUE", "MODALITY_CUE", "QUALIFIER", "CONTEXT"]
    stance: Literal["SUPPORTS", "REFUTES", "CONTEXT_ONLY"]


class DraftClaim(Contract):
    claim_id: Identifier
    subject_mention_id: Identifier
    object_mention_id: Identifier
    predicate: ClaimPredicate
    polarity: Polarity
    modality: Modality
    statement_kind: StatementKind
    relation_surface: str | None = None
    evidence: list[DraftEvidenceLink] = Field(min_length=1)
    qualifiers: list[DraftQualifier]
    attribution: Identifier
    author_stance: Literal["ASSERTS", "REFUTES", "NEUTRAL", "UNRESOLVED"]
    citation_refs: list[str]
    uncertainty_notes: list[str]


class ExtractionDraft(Contract):
    schema_version: Literal["1.0"] = "1.0"
    mentions: list[DraftMention]
    mention_links: list[DraftMentionLink]
    descriptions: list[DraftDescription]
    claims: list[DraftClaim]
    uncertainty_notes: list[str]
    empty_reason: Literal["NO_MEDICAL_CONTENT", "NO_SUPPORTED_RELATION", "NO_TARGET_RECORD"] | None = None


class SupportVerdict(Contract):
    record_id: Identifier
    verdict: Literal["SUPPORTED", "UNSUPPORTED", "UNCERTAIN"]
    reason_code: Identifier
    evidence: list[QuoteHint]


class SupportCheck(Contract):
    schema_version: Literal["1.0"] = "1.0"
    unit_id: Identifier
    coverage_complete: bool
    empty_supported: bool
    verdicts: list[SupportVerdict]
    uncertainty_notes: list[str]


class ExtractionCompleted(Contract):
    event_type: Literal["extraction.completed"] = "extraction.completed"
    event_schema_version: Literal["2.0"] = "2.0"
    event_id: Identifier
    extraction_run_id: Identifier
    document_version_id: Identifier
    result_schema_version: Literal["2.0"] = "2.0"
    result_uri: str = Field(pattern=r"^artifact://sha256/[0-9a-f]{64}$")
    result_hash: Hash
    extraction_profile_hash: Hash
    coverage_status: Literal["COMPLETE"] = "COMPLETE"
    mention_count: int = Field(ge=0)
    claim_count: int = Field(ge=0)
    completed_at: str


class ExtractionProblem(Contract):
    event_type: Literal["extraction.review.requested", "extraction.failed"]
    event_schema_version: Literal["1.0"] = "1.0"
    event_id: Identifier
    extraction_run_id: Identifier
    document_version_id: Identifier
    unit_ids: list[str]
    reason_code: Identifier
    report_uri: str = Field(pattern=r"^artifact://sha256/[0-9a-f]{64}$")
    created_at: str


class UnitArgs(Contract):
    unit_id: Identifier


class ContextArgs(UnitArgs):
    context_kind: Literal["PREVIOUS_PARAGRAPH", "NEXT_PARAGRAPH", "HEADING", "TABLE_CONTEXT"]
    block_ids: list[Identifier] = Field(min_length=1)


class ExtractArgs(UnitArgs):
    mode: Literal["TEXT_DIRECT", "TEXT_STAGED", "TABLE_CONTEXT"]
    profile_id: Identifier


class DraftArgs(Contract):
    draft_id: Identifier


class RepairArgs(DraftArgs):
    error_report_id: Identifier
    target_record_ids: list[Identifier] = Field(min_length=1)


class FinishArgs(UnitArgs):
    report_id: Identifier
    disposition: Literal["PASSED", "EMPTY_VALID", "REVIEW_REQUIRED", "BLOCKED_UPSTREAM"]


class ReviewArgs(Contract):
    reason_code: Identifier
    unresolved_ids: list[Identifier] = Field(min_length=1)
    artifact_refs: list[str]


class FinalizeArgs(Contract):
    expected_plan_revision: int = Field(ge=1)
    unit_ledger_hash: Hash


# Argument contract of each controller action (ControllerDraft.action_arguments; the router tool schema).
CONTROLLER_ARGUMENTS = {"INSPECT_UNIT": UnitArgs, "GET_CONTEXT": ContextArgs, "EXTRACT_RECORDS": ExtractArgs, "RESOLVE_SPANS": DraftArgs, "CHECK_RECORDS": DraftArgs, "REPAIR_RECORDS": RepairArgs, "SPLIT_UNIT": UnitArgs, "REQUEST_REVIEW": ReviewArgs, "FINISH_UNIT": FinishArgs, "FINALIZE_RUN": FinalizeArgs}


class ControllerDraft(Contract):
    action: Literal["INSPECT_UNIT", "GET_CONTEXT", "EXTRACT_RECORDS", "RESOLVE_SPANS", "CHECK_RECORDS", "REPAIR_RECORDS", "SPLIT_UNIT", "REQUEST_REVIEW", "FINISH_UNIT", "FINALIZE_RUN"]
    arguments: UnitArgs | ContextArgs | ExtractArgs | DraftArgs | RepairArgs | FinishArgs | ReviewArgs | FinalizeArgs
    reason_code: Identifier
    decision_summary: str = Field(min_length=1, max_length=500)
    expected_postcondition: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def action_arguments(self):
        expected = CONTROLLER_ARGUMENTS[self.action]
        if type(self.arguments) is not expected:
            raise ValueError("ACTION_ARGUMENTS_MISMATCH")
        return self


class ExtractionDecision(ControllerDraft):
    schema_version: Literal["1.0"] = "1.0"
    extraction_run_id: Identifier
    decision_id: Identifier
    plan_revision: int = Field(ge=1)
    observation_ids: list[Identifier] = Field(min_length=1)


class ExtractionPlan(Contract):
    schema_version: Literal["1.0"] = "1.0"
    extraction_run_id: Identifier
    plan_revision: int = Field(ge=1)
    extraction_profile_hash: Hash
    unit_ids: list[Identifier] = Field(min_length=1)
    completion_checks: list[str] = Field(min_length=1)
