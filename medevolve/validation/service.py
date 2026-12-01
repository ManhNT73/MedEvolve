"""Module 5 — Validation service: proposal -> gates -> ValidationResult -> status + events.

Consumes `proposal.created` (§12.1) and the document revision events of Module 1
(temporal revalidation, §14.4). Publishes `proposal.accepted` (to Module 6) and
`proposal.review.requested` (to the review UI) through the outbox.

Idempotency (§13.2): the validation key is a hash of the proposal, policy,
config, judge identity, KG revision and every input fact the gates read. The
same key replays the stored result — the judge is not called again — and the
status move, review task and events are all keyed, so redelivery or a crash
between steps never duplicates anything. In production, saving the result, the
status change, the audit entry and the outbox events share one PostgreSQL
transaction (transactional outbox, §9.3).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.enums import (
    MUTATING_ACTIONS,
    ActorRole,
    GateId,
    GateStatus,
    ProposalStatus,
    ReviewDecision,
    ReviewTaskKind,
    ReviewTaskStatus,
    TemporalStatus,
    ValidationDecision,
)
from medevolve.domain.errors import ContractViolation, DependencyBlocked, StaleSnapshotError
from medevolve.domain.hashing import event_id_for, sha256_hex, stable_hash, validation_id_for
from medevolve.domain.ports import (
    AuditLog,
    KGSnapshotReader,
    Outbox,
    ProcessedEvents,
    ProposalStore,
    ReviewRepository,
    UpstreamRecords,
    ValidationRepository,
)
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.state_machine import REVALIDATABLE, InvalidTransition
from medevolve.domain.validation import (
    KG_REVALIDATION_REQUESTED,
    KGRevalidationRequested,
    ProposalAccepted,
    ProposalReviewRequested,
    ReviewTask,
    ValidationChecks,
    ValidationResult,
)
from medevolve.validation.config import ValidationPolicyConfig
from medevolve.validation.context import FAILED_DEPENDENCY_STATUSES, ValidationInputs, gather_inputs
from medevolve.validation.gates import HUMAN_OVERRIDABLE_GATES, GateContext, GateRun, judge_request, run_gates
from medevolve.validation.judge import LexicalGroundingJudge, SemanticJudge
from medevolve.validation.transitions import Clock, StatusWriter, new_review_task, utc_now

_VERSION_TEMPORAL = {
    "CURRENT": TemporalStatus.CURRENT_UNCONFIRMED,
    "SUPERSEDED": TemporalStatus.SUPERSEDED,
    "SOURCE_REMOVED": TemporalStatus.RETRACTED_BY_SOURCE,
    "RETRACTED": TemporalStatus.RETRACTED_BY_SOURCE,
}


@dataclass
class ValidationOutcome:
    proposal: UpdateProposal
    result: ValidationResult
    previous_status: ProposalStatus
    replayed: bool
    review_task: ReviewTask | None = None
    audit_task: ReviewTask | None = None


@dataclass
class TemporalRevalidation:
    trigger_event_id: str
    revalidated: list[ValidationOutcome] = field(default_factory=list)
    # APPLIED/APPLYING proposals whose evidence changed: Module 6 must revalidate the KG entity.
    kg_revalidation_requested: list[str] = field(default_factory=list)


class ValidationService:
    """One instance per batch: the KG snapshot is fixed (§16.4 note), like Module 4."""

    PROPOSAL_CREATED_CONSUMER = "validation.proposal_created"
    DOCUMENT_EVENTS_CONSUMER = "validation.document_events"

    def __init__(
        self,
        *,
        kg: KGSnapshotReader,
        ledger: ProposalStore,
        upstream: UpstreamRecords,
        validations: ValidationRepository,
        reviews: ReviewRepository,
        audit: AuditLog,
        outbox: Outbox,
        processed: ProcessedEvents | None = None,
        config: ValidationPolicyConfig | None = None,
        judge: SemanticJudge | None = None,
        clock: Clock = utc_now,
        actor_id: str = "validation-service",
    ):
        self.kg = kg
        self.ledger = ledger
        self.upstream = upstream
        self.validations = validations
        self.reviews = reviews
        self.audit = audit
        self.outbox = outbox
        self.processed = processed
        self.config = config or ValidationPolicyConfig()
        self.judge = judge or LexicalGroundingJudge()
        self.clock = clock
        self.actor_id = actor_id
        self.writer = StatusWriter(ledger, audit, clock)
        self._config_hash = self.config.config_hash()

    # ------------------------------------------------------------- dependencies (paper §2)

    def dependency_state(self, proposal: UpdateProposal) -> str:
        """SATISFIED / BLOCKED / FAILED for a KG-changing proposal's `depends_on`.

        Dependencies introduce concepts this proposal references. It is validated against the graph
        only once all of them are APPLIED (dependency order). A deferred dependency blocks it
        (it stays READY_FOR_VALIDATION); a rejected one lets it through to V3, which rejects it if
        the concept it needs does not exist.
        """
        if not proposal.mutates_kg or not proposal.depends_on:
            return "SATISFIED"
        state = "SATISFIED"
        for dep_id in proposal.depends_on:
            dep = self.ledger.get(dep_id)
            if dep is None or dep.status in FAILED_DEPENDENCY_STATUSES:
                return "FAILED"
            if dep.status is not ProposalStatus.APPLIED:
                state = "BLOCKED"
        return state

    def is_blocked(self, proposal: UpdateProposal) -> bool:
        return proposal.status is ProposalStatus.READY_FOR_VALIDATION and self.dependency_state(proposal) == "BLOCKED"

    # ------------------------------------------------------------- entry points

    def validate(self, proposal_id: str, *, reason: str = "proposal.created") -> ValidationOutcome:
        proposal = self.ledger.get(proposal_id)
        if proposal is None:
            raise KeyError(proposal_id)
        if proposal.status not in REVALIDATABLE:
            raise InvalidTransition(f"{proposal_id} is {proposal.status}; it cannot be (re)validated")
        if self.is_blocked(proposal):
            raise DependencyBlocked(f"{proposal_id} waits for {proposal.depends_on}")
        if self.kg.revision < proposal.kg_revision_at_decision:
            raise StaleSnapshotError(
                f"proposal decided at KG r{proposal.kg_revision_at_decision}, validator has r{self.kg.revision}"
            )
        inputs = gather_inputs(proposal, self.upstream, self.ledger)
        key = self._validation_key(proposal, inputs)
        result = self.validations.get_by_key(key)
        replayed = result is not None
        if result is None:
            run = run_gates(GateContext(self.config, self.kg, inputs, self.judge))
            result, _ = self.validations.save(self._build_result(proposal, key, run))
        return self._apply(proposal, result, replayed, reason)

    def prefetch_judgements(self, proposal_ids: list[str], *, max_workers: int) -> int:
        """Ask the V4 judge for these proposals in parallel, before they are validated one by one.

        The judge's input (statement + quoted evidence) depends only on the proposal and Module 2's
        records, never on the graph, and its answers are cached by that input: the sequential
        validation that follows (`validate`, on the current graph) replays them, so only wall time
        changes. Proposals whose validation is already stored, or that V4 would not judge, are skipped.
        Returns the number of distinct judge requests made (cached ones cost nothing).
        """
        if max_workers <= 1 or self.config.gate_profile == "STRUCTURAL_ONLY_ABLATION" or not hasattr(self.judge, "cache"):
            return 0
        requests: dict[str, Any] = {}
        for pid in proposal_ids:
            proposal = self.ledger.get(pid)
            if (proposal is None or proposal.status not in REVALIDATABLE
                    or proposal.action not in self.config.semantic_check_actions):
                continue
            inputs = gather_inputs(proposal, self.upstream, self.ledger)
            if self.validations.get_by_key(self._validation_key(proposal, inputs)) is not None:
                continue
            request = judge_request(GateContext(self.config, self.kg, inputs, self.judge))
            if request is not None:
                requests.setdefault(request.input_hash(), request)
        if requests:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(requests))) as pool:
                list(pool.map(self.judge.judge, requests.values()))
        return len(requests)

    def validate_ready(self) -> list[ValidationOutcome]:
        """Validate every READY proposal whose dependencies allow it; blocked ones stay READY."""
        ready = self.ledger.find_by_status(ProposalStatus.READY_FOR_VALIDATION)
        return [self.validate(p.proposal_id) for p in ready if not self.is_blocked(p)]

    def handle_update_applied(self, event: dict[str, Any]) -> list[ValidationOutcome]:
        """Consumer of `kg.update.applied`: proposals blocked on the applied one become validatable.

        The service's KG snapshot must already include the applied revision (one instance per batch:
        build a new one on the new snapshot).
        """
        if event.get("event_type") != "kg.update.applied":
            raise ContractViolation(f"unexpected event {event.get('event_type')!r}")
        if event.get("update_kind") != "APPLY" or not event.get("proposal_id"):
            return []
        out = []
        for dep in self.ledger.find_dependents(event["proposal_id"]):
            if dep.status is ProposalStatus.READY_FOR_VALIDATION and not self.is_blocked(dep):
                out.append(self.validate(dep.proposal_id, reason="dependency.applied"))
        return out

    def handle_proposal_created(self, event: dict[str, Any]) -> ValidationOutcome | None:
        """Consumer of `proposal.created`. Redelivery of a handled event is a no-op."""
        if event.get("event_type") != "proposal.created":
            raise ContractViolation(f"unexpected event {event.get('event_type')!r}")
        proposal = self.ledger.get(event["proposal_id"])
        if proposal is None:
            raise ContractViolation(f"proposal.created for unknown proposal {event['proposal_id']}")
        outcome = None
        # A blocked proposal is ACKed too: `kg.update.applied` of its dependency wakes it up
        # (`handle_update_applied`), and `validate_ready` picks it up in the next cycle.
        if proposal.status is ProposalStatus.READY_FOR_VALIDATION and not self.is_blocked(proposal):
            outcome = self.validate(proposal.proposal_id)
        # ACK only after the outcome is durable.
        if self.processed is not None:
            self.processed.mark_processed(self.PROPOSAL_CREATED_CONSUMER, event["event_id"])
        return outcome

    def on_document_event(self, event: dict[str, Any]) -> TemporalRevalidation:
        """Temporal validity (§8.1 dim. 5, §14.4): a source correction/removal revalidates dependents.

        Reads the version status from `UpstreamRecords`, which Module 1 has already updated
        before publishing the event.
        """
        event_type, event_id = event.get("event_type"), event["event_id"]
        out = TemporalRevalidation(trigger_event_id=event_id)
        if self.processed is not None and self.processed.is_processed(self.DOCUMENT_EVENTS_CONSUMER, event_id):
            return out
        if event_type in ("document.version.superseded", "document.current_version.changed"):
            versions = [event["previous_document_version_id"], event["document_version_id"]]
        elif event_type == "document.source_removed":
            versions = [event["document_version_id"]] if event.get("document_version_id") else []
        else:
            raise ContractViolation(f"unexpected document event {event_type!r}")

        for version_id in dict.fromkeys(versions):
            view = self.upstream.get_document_version(version_id)
            temporal = _VERSION_TEMPORAL.get(view.status, TemporalStatus.UNKNOWN) if view else TemporalStatus.UNKNOWN
            for proposal in self.ledger.find_by_document_version(version_id):
                if proposal.status in REVALIDATABLE and not self.is_blocked(proposal):
                    out.revalidated.append(self.validate(proposal.proposal_id, reason=event_type))
                elif proposal.status in (ProposalStatus.APPLYING, ProposalStatus.APPLIED) and (
                    temporal is not TemporalStatus.CURRENT_UNCONFIRMED
                ):
                    msg = KGRevalidationRequested(
                        event_id=event_id_for(KG_REVALIDATION_REQUESTED, f"{event_id}:{proposal.proposal_id}"),
                        proposal_id=proposal.proposal_id,
                        document_version_id=version_id,
                        temporal_status=temporal,
                        trigger_event_id=event_id,
                    )
                    self.outbox.enqueue(msg.event_type, proposal.proposal_id, msg.model_dump(mode="json"))
                    out.kg_revalidation_requested.append(proposal.proposal_id)
        if self.processed is not None:
            self.processed.mark_processed(self.DOCUMENT_EVENTS_CONSUMER, event_id)
        return out

    # ------------------------------------------------------------- internals

    def _validation_key(self, proposal: UpdateProposal, inputs: ValidationInputs) -> str:
        return stable_hash(
            {
                "proposal": proposal.idempotency_key,
                "policy_version": self.config.policy_version,
                "config_hash": self._config_hash,
                "evaluator_version": self.config.evaluator_version,
                "judge": self.judge.identity(),
                "kg_revision": self.kg.revision,
                "mesh_snapshot_id": self.kg.mesh_snapshot_id,
                "inputs": inputs.fingerprint(),
            }
        )

    def _audit_sample(self, proposal: UpdateProposal, decision: ValidationDecision) -> bool:
        """Deterministic random audit of auto-accepted proposals (§8.5)."""
        if decision is not ValidationDecision.ACCEPTED or proposal.action not in MUTATING_ACTIONS:
            return False
        draw = int(sha256_hex(f"{self.config.audit_sample_seed}:{proposal.proposal_id}")[:8], 16) / 0xFFFFFFFF
        return draw < self.config.audit_sample_rate

    def _build_result(self, proposal: UpdateProposal, key: str, run: GateRun) -> ValidationResult:
        return ValidationResult(
            validation_run_id=validation_id_for("run", key),
            validation_key=key,
            proposal_id=proposal.proposal_id,
            proposal_idempotency_key=proposal.idempotency_key,
            action=proposal.action,
            checks=ValidationChecks(
                schema_valid=next(g for g in run.gates if g.gate is GateId.V0_SCHEMA).status is not GateStatus.FAIL,
                evidence_grounded=run.evidence_grounded,
                source_policy_passed=run.source_policy_passed,
                semantic_consistency=run.semantic_consistency,
                independent_corroboration=run.corroboration,
                temporal_status=run.temporal_status,
            ),
            gates=run.gates,
            risk_level=run.risk_level,
            decision=run.decision,
            reasons=run.reasons,
            review_required=run.decision is ValidationDecision.PENDING_REVIEW,
            review_reasons=run.review_reasons,
            policy_version=self.config.policy_version,
            config_hash=self._config_hash,
            evaluator_version=self.config.evaluator_version,
            kg_revision_validated=self.kg.revision,
            mesh_snapshot_id=self.kg.mesh_snapshot_id,
            judge=run.judge,
            audit_sample=self._audit_sample(proposal, run.decision),
            validated_at=self.clock().isoformat(),
        )

    def _approving_task(self, proposal_id: str) -> ReviewTask | None:
        approved = [
            t
            for t in self.reviews.for_proposal(proposal_id)
            if t.kind is ReviewTaskKind.PRE_APPLY and t.decision is ReviewDecision.APPROVE
        ]
        return approved[-1] if approved else None

    def _target_status(self, proposal: UpdateProposal, result: ValidationResult) -> tuple[ProposalStatus, str | None]:
        """Map the decision onto the state machine. Returns (status, approving review task id)."""
        if proposal.status is not ProposalStatus.APPROVED_BY_HUMAN:
            return ProposalStatus(result.decision.value), None
        # Revalidating a human-approved proposal (e.g. after a 409): the approval survives only
        # if no hard gate fails and no new reason for review appeared since the human looked.
        hard = None
        for g in result.gates:
            if g.gate in HUMAN_OVERRIDABLE_GATES or g.disposition in (None, ValidationDecision.PENDING_REVIEW):
                continue
            if hard is None or g.disposition is ValidationDecision.REJECTED:
                hard = g.disposition
        if hard is not None:
            return ProposalStatus(hard.value), None
        task = self._approving_task(proposal.proposal_id)
        overridable = {c for g in result.gates if g.gate in HUMAN_OVERRIDABLE_GATES for c in g.codes}
        new_reasons = set(result.review_reasons) - overridable - set(task.reasons if task else [])
        if task is None or new_reasons:
            return ProposalStatus.PENDING_REVIEW, None
        return ProposalStatus.APPROVED_BY_HUMAN, task.review_task_id

    def _apply(
        self, proposal: UpdateProposal, result: ValidationResult, replayed: bool, reason: str
    ) -> ValidationOutcome:
        previous = proposal.status
        target, approving_task_id = self._target_status(proposal, result)
        proposal = self.writer.move(
            proposal,
            target,
            actor_id=self.actor_id,
            role=ActorRole.VALIDATOR_SERVICE,
            reason=f"{reason}: {result.decision.value} {','.join(result.reasons)}".strip(),
            validation_run_id=result.validation_run_id,
        )
        now = self.clock().isoformat()
        review_task = audit_task = None

        if target is ProposalStatus.PENDING_REVIEW:
            review_task, created = self.reviews.add(new_review_task(ReviewTaskKind.PRE_APPLY, result, now))
            if created:
                self._publish_review(review_task, proposal)
        # A newer run replaces older open pre-apply tasks of this proposal.
        for task in self.reviews.for_proposal(proposal.proposal_id):
            if (
                task.status is ReviewTaskStatus.OPEN
                and task.kind is ReviewTaskKind.PRE_APPLY
                and task.validation_run_id != result.validation_run_id
            ):
                self.reviews.replace(
                    task.model_copy(
                        update={
                            "status": ReviewTaskStatus.SUPERSEDED,
                            "superseded_by_validation_run_id": result.validation_run_id,
                        }
                    )
                )

        if target in (ProposalStatus.ACCEPTED, ProposalStatus.APPROVED_BY_HUMAN) and proposal.mutates_kg:
            event = ProposalAccepted.build(result, target, proposal.idempotency_key, approving_task_id)
            self.outbox.enqueue(event.event_type, proposal.proposal_id, event.model_dump(mode="json"))
        if target is ProposalStatus.ACCEPTED and result.audit_sample:
            audit_task, created = self.reviews.add(new_review_task(ReviewTaskKind.POST_ACCEPT_AUDIT, result, now))
            if created:
                self._publish_review(audit_task, proposal)
        return ValidationOutcome(proposal, result, previous, replayed, review_task, audit_task)

    def _publish_review(self, task: ReviewTask, proposal: UpdateProposal) -> None:
        event = ProposalReviewRequested.build(task, proposal.action)
        self.outbox.enqueue(event.event_type, task.review_task_id, event.model_dump(mode="json"))
