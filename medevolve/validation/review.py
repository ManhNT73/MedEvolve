"""Human review gate (§8.3 PENDING_REVIEW -> APPROVED/REJECTED_BY_HUMAN, §8.5, §12.4).

* Only `clinical_reviewer` decides; an assigned task can only be decided by its assignee.
* A decision needs a reason and is audited; label corrections are stored on the
  task for evaluation and never edit the proposal (one proposal = one change).
* Deciding the same task twice with the same decision is a no-op; a different
  decision is a conflict (reopen instead).
* Reopen (REJECTED -> PENDING_REVIEW, audited) is allowed only when the rejection
  came from the semantic judge: schema, evidence-span, provenance, ontology and
  graph-integrity failures are invariants, not opinions.
* Post-accept audit tasks (§8.5) never block apply; a disagreement stops an
  unapplied proposal or flags an applied one for compensation by Module 6.
"""

from __future__ import annotations

from typing import Any

from medevolve.domain.enums import (
    ActorRole,
    ProposalStatus,
    ReviewDecision,
    ReviewTaskKind,
    ReviewTaskStatus,
    ValidationDecision,
)
from medevolve.domain.errors import ReviewConflict
from medevolve.domain.ports import AuditLog, Outbox, ProposalStore, ReviewRepository, ValidationRepository
from medevolve.domain.validation import ProposalAccepted, ProposalReviewRequested, ReviewTask
from medevolve.validation.gates import HUMAN_OVERRIDABLE_GATES
from medevolve.validation.transitions import Clock, StatusWriter, new_review_task, utc_now


class ReviewService:
    def __init__(
        self,
        *,
        ledger: ProposalStore,
        validations: ValidationRepository,
        reviews: ReviewRepository,
        audit: AuditLog,
        outbox: Outbox,
        clock: Clock = utc_now,
    ):
        self.ledger = ledger
        self.validations = validations
        self.reviews = reviews
        self.audit = audit
        self.outbox = outbox
        self.clock = clock
        self.writer = StatusWriter(ledger, audit, clock)

    def queue(self) -> list[ReviewTask]:
        return self.reviews.open_tasks()

    def decide(
        self,
        review_task_id: str,
        *,
        reviewer_id: str,
        role: ActorRole,
        decision: ReviewDecision,
        reason: str,
        label_corrections: dict[str, Any] | None = None,
    ) -> ReviewTask:
        task = self.reviews.get(review_task_id)
        if task is None:
            raise KeyError(review_task_id)
        if role is not task.required_role:
            raise PermissionError(f"role {role} may not decide review tasks (needs {task.required_role})")
        if task.assigned_reviewer_id and task.assigned_reviewer_id != reviewer_id:
            raise PermissionError(f"task {review_task_id} is assigned to another reviewer")
        if not reason.strip():
            raise ValueError("a review decision needs a reason (§12.4 audit)")
        if task.status is ReviewTaskStatus.DECIDED:
            if task.decision is decision and task.decided_by == reviewer_id:
                return task
            raise ReviewConflict(f"task {review_task_id} was already decided {task.decision} by {task.decided_by}")
        if task.status is ReviewTaskStatus.SUPERSEDED:
            raise ReviewConflict(f"task {review_task_id} was superseded by a newer validation run")

        proposal = self.ledger.get(task.proposal_id)
        result = self.validations.get(task.validation_run_id)
        if proposal is None or result is None:
            raise ReviewConflict(f"task {review_task_id} refers to a missing proposal/validation run")
        requires_compensation = False

        if task.kind is ReviewTaskKind.PRE_APPLY:
            latest = self.validations.latest_for(proposal.proposal_id)
            if (
                proposal.status is not ProposalStatus.PENDING_REVIEW
                or latest is None
                or latest.validation_run_id != task.validation_run_id
            ):
                raise ReviewConflict(f"proposal {proposal.proposal_id} is {proposal.status}; task is stale")
            target = (
                ProposalStatus.APPROVED_BY_HUMAN if decision is ReviewDecision.APPROVE else ProposalStatus.REJECTED_BY_HUMAN
            )
            proposal = self.writer.move(
                proposal, target, actor_id=reviewer_id, role=role, reason=reason,
                validation_run_id=task.validation_run_id, review_task_id=task.review_task_id,
            )
            if target is ProposalStatus.APPROVED_BY_HUMAN and proposal.mutates_kg:
                event = ProposalAccepted.build(result, target, proposal.idempotency_key, task.review_task_id)
                self.outbox.enqueue(event.event_type, proposal.proposal_id, event.model_dump(mode="json"))
        elif decision is ReviewDecision.REJECT:  # post-accept audit disagreed
            if proposal.status is ProposalStatus.ACCEPTED:
                proposal = self.writer.move(
                    proposal, ProposalStatus.REJECTED_BY_HUMAN, actor_id=reviewer_id, role=role, reason=reason,
                    validation_run_id=task.validation_run_id, review_task_id=task.review_task_id,
                )
            elif proposal.status in (ProposalStatus.APPLYING, ProposalStatus.APPLIED):
                # History is never deleted: Module 6 issues a compensating event (§13.4).
                requires_compensation = True

        decided = task.model_copy(
            update={
                "status": ReviewTaskStatus.DECIDED,
                "decision": decision,
                "decided_by": reviewer_id,
                "decided_at": self.clock().isoformat(),
                "decision_reason": reason,
                "label_corrections": dict(label_corrections or {}),
                "requires_compensation": requires_compensation,
            }
        )
        self.reviews.replace(decided)
        return decided

    def reopen(self, proposal_id: str, *, actor_id: str, role: ActorRole, reason: str) -> ReviewTask:
        """REJECTED / REJECTED_BY_HUMAN -> PENDING_REVIEW with a new review task (§12.4)."""
        proposal = self.ledger.get(proposal_id)
        if proposal is None:
            raise KeyError(proposal_id)
        if not reason.strip():
            raise ValueError("reopening needs a reason (§12.4 audit)")
        latest = self.validations.latest_for(proposal_id)
        if latest is None:
            raise ReviewConflict(f"{proposal_id} has no validation run to review")
        if proposal.status is ProposalStatus.REJECTED:
            hard = sorted(
                g.gate.value
                for g in latest.gates
                if g.disposition is ValidationDecision.REJECTED and g.gate not in HUMAN_OVERRIDABLE_GATES
            )
            if hard or latest.decision is not ValidationDecision.REJECTED:
                raise ReviewConflict(f"{proposal_id} was rejected by non-overridable gates {hard}")
        reopen_count = sum(
            1
            for e in self.audit.for_proposal(proposal_id)
            if e.to_status is ProposalStatus.PENDING_REVIEW
            and e.from_status in (ProposalStatus.REJECTED, ProposalStatus.REJECTED_BY_HUMAN)
        )
        task = new_review_task(
            ReviewTaskKind.PRE_APPLY,
            latest,
            self.clock().isoformat(),
            salt=f"reopen-{reopen_count}",
            reasons=["REOPENED_BY_HUMAN", *latest.reasons],
        )
        self.writer.move(
            proposal, ProposalStatus.PENDING_REVIEW, actor_id=actor_id, role=role, reason=reason,
            validation_run_id=latest.validation_run_id, review_task_id=task.review_task_id,
        )
        task, created = self.reviews.add(task)
        if created:
            event = ProposalReviewRequested.build(task, proposal.action)
            self.outbox.enqueue(event.event_type, task.review_task_id, event.model_dump(mode="json"))
        return task
