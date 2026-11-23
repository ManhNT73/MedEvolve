"""Status changes with state-machine checks, compare-and-set and an audit entry (§8.3, §12.4)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from medevolve.domain.enums import ActorRole, ProposalStatus, ReviewTaskKind
from medevolve.domain.hashing import validation_id_for
from medevolve.domain.ports import AuditLog, ProposalStore
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.state_machine import check_transition
from medevolve.domain.validation import AuditEntry, ReviewTask, ValidationResult

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


class StatusWriter:
    def __init__(self, ledger: ProposalStore, audit: AuditLog, clock: Clock):
        self.ledger = ledger
        self.audit = audit
        self.clock = clock

    def move(
        self,
        proposal: UpdateProposal,
        target: ProposalStatus,
        *,
        actor_id: str,
        role: ActorRole,
        reason: str,
        validation_run_id: str | None = None,
        review_task_id: str | None = None,
    ) -> UpdateProposal:
        """Idempotent: re-running the same move (same run/task) after a crash records nothing new."""
        already = any(
            e.validation_run_id == validation_run_id and e.review_task_id == review_task_id and e.to_status is target
            for e in self.audit.for_proposal(proposal.proposal_id)
        )
        if already and proposal.status is target:
            return proposal
        current = proposal.status
        check_transition(current, target, role)
        if target is not current:
            proposal = self.ledger.compare_and_set_status(proposal.proposal_id, current, target)
        self.audit.append(
            AuditEntry(
                audit_id=validation_id_for(
                    "audit", proposal.proposal_id, current.value, target.value, validation_run_id or "",
                    review_task_id or "",
                ),
                proposal_id=proposal.proposal_id,
                from_status=current,
                to_status=target,
                actor_id=actor_id,
                actor_role=role,
                reason=reason,
                validation_run_id=validation_run_id,
                review_task_id=review_task_id,
                at=self.clock().isoformat(),
            )
        )
        return proposal


def new_review_task(
    kind: ReviewTaskKind, result: ValidationResult, created_at: str, *, salt: str = "", reasons: list[str] | None = None
) -> ReviewTask:
    return ReviewTask(
        review_task_id=validation_id_for("review", result.proposal_id, result.validation_run_id, kind.value, salt),
        kind=kind,
        proposal_id=result.proposal_id,
        validation_run_id=result.validation_run_id,
        risk_level=result.risk_level,
        reasons=reasons if reasons is not None else (result.review_reasons or result.reasons),
        created_at=created_at,
    )
