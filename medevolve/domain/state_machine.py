"""Proposal state machine (§8.3) with the role allowed to make each move (§12.4).

The spec diagram is extended with the edges that revalidation needs (§13.3:
stale revision, §14.4: source correction) and with the audited human reopen of
a rejected proposal (§12.4). Every move is written to the audit log by the
caller; nothing here deletes history.
"""

from __future__ import annotations

from medevolve.domain.enums import ActorRole, ProposalStatus

S = ProposalStatus

# Statuses a validation run may start from. REJECTED/REJECTED_BY_HUMAN need an
# audited human reopen first; APPLYING/APPLIED belong to Module 6.
REVALIDATABLE: frozenset[ProposalStatus] = frozenset(
    {S.READY_FOR_VALIDATION, S.NEEDS_MORE_EVIDENCE, S.PENDING_REVIEW, S.ACCEPTED, S.APPROVED_BY_HUMAN}
)

# Statuses Module 6 may apply from (§16.5).
APPLICABLE: frozenset[ProposalStatus] = frozenset({S.ACCEPTED, S.APPROVED_BY_HUMAN})

_VALIDATION_OUTCOMES = {S.ACCEPTED, S.REJECTED, S.NEEDS_MORE_EVIDENCE, S.PENDING_REVIEW}

TRANSITIONS: dict[ProposalStatus, dict[ProposalStatus, frozenset[ActorRole]]] = {
    S.DRAFT: {S.READY_FOR_VALIDATION: frozenset({ActorRole.AGENT_WORKER})},
    S.READY_FOR_VALIDATION: {s: frozenset({ActorRole.VALIDATOR_SERVICE}) for s in _VALIDATION_OUTCOMES},
    # Revalidation once more evidence / a new snapshot is available.
    S.NEEDS_MORE_EVIDENCE: {s: frozenset({ActorRole.VALIDATOR_SERVICE}) for s in _VALIDATION_OUTCOMES},
    S.PENDING_REVIEW: {
        S.APPROVED_BY_HUMAN: frozenset({ActorRole.CLINICAL_REVIEWER}),
        S.REJECTED_BY_HUMAN: frozenset({ActorRole.CLINICAL_REVIEWER}),
        # Revalidation (e.g. source retracted while the task was open).
        S.PENDING_REVIEW: frozenset({ActorRole.VALIDATOR_SERVICE}),
        S.REJECTED: frozenset({ActorRole.VALIDATOR_SERVICE}),
        S.NEEDS_MORE_EVIDENCE: frozenset({ActorRole.VALIDATOR_SERVICE}),
    },
    S.ACCEPTED: {
        S.APPLYING: frozenset({ActorRole.KG_WRITER}),
        # A random post-accept audit can still stop an unapplied proposal (§8.5).
        S.REJECTED_BY_HUMAN: frozenset({ActorRole.CLINICAL_REVIEWER}),
        # Revalidation after a stale-revision conflict (§13.3).
        **{s: frozenset({ActorRole.VALIDATOR_SERVICE}) for s in _VALIDATION_OUTCOMES},
    },
    S.APPROVED_BY_HUMAN: {
        S.APPLYING: frozenset({ActorRole.KG_WRITER}),
        # Revalidation keeps the human approval only if the automatic gates still pass and no
        # new reason for review appeared; otherwise it goes back to a human.
        S.APPROVED_BY_HUMAN: frozenset({ActorRole.VALIDATOR_SERVICE}),
        S.PENDING_REVIEW: frozenset({ActorRole.VALIDATOR_SERVICE}),
        S.REJECTED: frozenset({ActorRole.VALIDATOR_SERVICE}),
        S.NEEDS_MORE_EVIDENCE: frozenset({ActorRole.VALIDATOR_SERVICE}),
    },
    # Audited human reopen (§12.4).
    S.REJECTED: {S.PENDING_REVIEW: frozenset({ActorRole.CLINICAL_REVIEWER, ActorRole.ADMIN})},
    S.REJECTED_BY_HUMAN: {S.PENDING_REVIEW: frozenset({ActorRole.CLINICAL_REVIEWER, ActorRole.ADMIN})},
    S.APPLYING: {S.APPLIED: frozenset({ActorRole.KG_WRITER}), S.APPLY_FAILED: frozenset({ActorRole.KG_WRITER})},
    S.APPLY_FAILED: {
        S.APPLYING: frozenset({ActorRole.KG_WRITER}),
        S.MANUAL_RECOVERY: frozenset({ActorRole.KG_WRITER, ActorRole.ADMIN}),
    },
    S.APPLIED: {},
    S.MANUAL_RECOVERY: {},
}


class InvalidTransition(ValueError):
    """The move is not in §8.3 or the actor's role may not make it."""


def check_transition(current: ProposalStatus, new: ProposalStatus, role: ActorRole) -> None:
    allowed = TRANSITIONS.get(current, {})
    if new not in allowed:
        raise InvalidTransition(f"{current} -> {new} is not a valid proposal transition")
    if role not in allowed[new]:
        raise InvalidTransition(f"role {role} may not move a proposal {current} -> {new}")
