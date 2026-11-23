"""Module 5 contracts: ValidationResult (§11.5), review tasks, audit entries and events (§12.1).

`ValidationResult` keeps the §11.5 fields (`checks`, `risk_level`, `decision`,
`reasons`, `policy_version`, `review_required`) and adds [ĐỀ XUẤT] fields that
Module 6 and the evaluation need: per-gate results, the KG revision validated
against (the `expected_kg_revision` of the apply call, §12.3), a deterministic
`validation_key`, and the judge record required by §8.5.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from medevolve.domain.enums import (
    ActorRole,
    CorroborationStatus,
    GateId,
    GateStatus,
    JudgeVerdict,
    ProposalStatus,
    ReviewDecision,
    ReviewTaskKind,
    ReviewTaskStatus,
    RiskLevel,
    TemporalStatus,
    UpdateAction,
    ValidationDecision,
)
from medevolve.domain.hashing import event_id_for
from medevolve.domain.schemas import SCHEMA_VERSION, SHA256_PATTERN, ContractModel

SemanticConsistency = Literal["PASS", "FAIL", "UNCERTAIN", "NOT_EVALUATED"]


class GateResult(ContractModel):
    gate: GateId
    status: GateStatus
    # What this gate requires of the proposal; None = no constraint. The most severe
    # disposition across gates becomes the decision (DECISION_SEVERITY).
    disposition: ValidationDecision | None = None
    codes: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class ValidationChecks(ContractModel):
    """The §11.5 `checks` block: one signal per dimension, never merged into one score (§15.1)."""

    schema_valid: bool
    evidence_grounded: bool
    source_policy_passed: bool
    semantic_consistency: SemanticConsistency
    independent_corroboration: CorroborationStatus
    temporal_status: TemporalStatus


class JudgeRecord(ContractModel):
    """Everything §8.5 asks to log about an LLM-as-a-judge call (no chain-of-thought)."""

    judge_name: str
    model_id: str | None = None
    model_version: str | None = None
    temperature: float | None = None
    prompt_version: str | None = None
    prompt_hash: str | None = Field(default=None, pattern=SHA256_PATTERN)
    input_hash: str = Field(pattern=SHA256_PATTERN)
    raw_output: str | None = None
    verdict: JudgeVerdict
    cited_evidence_ids: list[str] = Field(default_factory=list)
    qualifiers_complete: bool | None = None
    missing_conditions: list[str] = Field(default_factory=list)
    error_code: str | None = None
    cached: bool = False


class ValidationResult(ContractModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    validation_run_id: str
    # [ĐỀ XUẤT] hash(proposal, policy, config, judge identity, KG revision, inputs); same key -> replay.
    validation_key: str = Field(pattern=SHA256_PATTERN)
    proposal_id: str
    proposal_idempotency_key: str = Field(pattern=SHA256_PATTERN)
    action: UpdateAction
    checks: ValidationChecks
    gates: list[GateResult]
    risk_level: RiskLevel
    decision: ValidationDecision
    # Short reason codes from the gates that drove the decision.
    reasons: list[str] = Field(default_factory=list)
    review_required: bool
    # Why a human must look at it (subset of the V5/V2/V4 codes).
    review_reasons: list[str] = Field(default_factory=list)
    policy_version: str
    config_hash: str = Field(pattern=SHA256_PATTERN)
    evaluator_version: str
    kg_revision_validated: int = Field(ge=0)
    mesh_snapshot_id: str
    judge: JudgeRecord | None = None
    # Selected for a random post-accept audit (§8.5).
    audit_sample: bool = False
    # Wall-clock metadata only; not part of any key.
    validated_at: str

    def gate(self, gate: GateId) -> GateResult:
        return next(g for g in self.gates if g.gate is gate)


# ------------------------------------------------------------------ review


class ReviewTask(ContractModel):
    review_task_id: str
    kind: ReviewTaskKind
    proposal_id: str
    validation_run_id: str
    status: ReviewTaskStatus = ReviewTaskStatus.OPEN
    required_role: ActorRole = ActorRole.CLINICAL_REVIEWER
    # Optional assignment; when set only this reviewer may decide (§12.4 "phạm vi được phân công").
    assigned_reviewer_id: str | None = None
    risk_level: RiskLevel
    reasons: list[str] = Field(default_factory=list)
    created_at: str
    decision: ReviewDecision | None = None
    decided_by: str | None = None
    decided_at: str | None = None
    decision_reason: str | None = None
    # Expert label corrections kept for evaluation (§8.5); they never edit the proposal.
    label_corrections: dict[str, Any] = Field(default_factory=dict)
    # Post-accept audit disagreed with a proposal that was already applied: Module 6 must compensate.
    requires_compensation: bool = False
    superseded_by_validation_run_id: str | None = None


class AuditEntry(ContractModel):
    """Append-only record of every status change (§12.4: audit every human decision)."""

    audit_id: str
    proposal_id: str
    from_status: ProposalStatus
    to_status: ProposalStatus
    actor_id: str
    actor_role: ActorRole
    reason: str
    validation_run_id: str | None = None
    review_task_id: str | None = None
    at: str


# ------------------------------------------------------------------ events

PROPOSAL_ACCEPTED = "proposal.accepted"
PROPOSAL_REVIEW_REQUESTED = "proposal.review.requested"
# [ĐỀ XUẤT] Not in §12.1: an APPLIED entity's evidence changed at the source (§14.4);
# Module 6 marks it NEEDS_REVALIDATION / RETRACTED_BY_SOURCE.
KG_REVALIDATION_REQUESTED = "kg.revalidation.requested"


class ProposalAccepted(ContractModel):
    """Consumed by Module 6. `expected_kg_revision` is what the apply call must send (§12.3)."""

    event_type: Literal["proposal.accepted"] = PROPOSAL_ACCEPTED
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_id: str
    proposal_id: str
    idempotency_key: str
    action: UpdateAction
    status: Literal[ProposalStatus.ACCEPTED, ProposalStatus.APPROVED_BY_HUMAN]
    validation_run_id: str
    review_task_id: str | None = None
    expected_kg_revision: int
    mesh_snapshot_id: str
    risk_level: RiskLevel

    @classmethod
    def build(
        cls,
        result: ValidationResult,
        status: ProposalStatus,
        idempotency_key: str,
        review_task_id: str | None = None,
    ) -> ProposalAccepted:
        # One event per (validation run, approval): a revalidated proposal gets a new event.
        aggregate = f"{result.validation_run_id}:{review_task_id or '-'}"
        return cls(
            event_id=event_id_for(PROPOSAL_ACCEPTED, aggregate),
            proposal_id=result.proposal_id,
            idempotency_key=idempotency_key,
            action=result.action,
            status=status,
            validation_run_id=result.validation_run_id,
            review_task_id=review_task_id,
            expected_kg_revision=result.kg_revision_validated,
            mesh_snapshot_id=result.mesh_snapshot_id,
            risk_level=result.risk_level,
        )


class ProposalReviewRequested(ContractModel):
    event_type: Literal["proposal.review.requested"] = PROPOSAL_REVIEW_REQUESTED
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_id: str
    review_task_id: str
    kind: ReviewTaskKind
    proposal_id: str
    validation_run_id: str
    action: UpdateAction
    risk_level: RiskLevel
    reasons: list[str]

    @classmethod
    def build(cls, task: ReviewTask, action: UpdateAction) -> ProposalReviewRequested:
        return cls(
            event_id=event_id_for(PROPOSAL_REVIEW_REQUESTED, task.review_task_id),
            review_task_id=task.review_task_id,
            kind=task.kind,
            proposal_id=task.proposal_id,
            validation_run_id=task.validation_run_id,
            action=action,
            risk_level=task.risk_level,
            reasons=task.reasons,
        )


class KGRevalidationRequested(ContractModel):
    event_type: Literal["kg.revalidation.requested"] = KG_REVALIDATION_REQUESTED
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_id: str
    proposal_id: str
    document_version_id: str
    temporal_status: TemporalStatus
    trigger_event_id: str
