"""Module 6 — KG Evolution Service: the only writer of the accepted local layer (§9). No LLM.

Apply (§12.3, §16.5), in this order:
 1. role `kg_writer` (403), the request's idempotency key is the proposal's (422);
 2. an APPLY already committed for the proposal -> the stored update event (200, §13.2 step 6);
    a graph commit without its `update_events` row (crash between the two stores) is finished first;
 3. proposal in ACCEPTED / APPROVED_BY_HUMAN (or resuming APPLYING / APPLY_FAILED), mutating (422);
 4. the validation run is the proposal's latest, approved it (audit trail), and was validated at
    `expected_kg_revision` on the proposal's MeSH snapshot (422);
 5. optimistic concurrency (§13.3): graph newer than `expected_kg_revision` -> 409, unless the
    policy may *prove* the intermediate commits disjoint from every key the validation read;
 6. patch built on the current graph; official-MeSH and provenance guards run on the patch (§16.5);
    a precondition that no longer holds is a 409, a broken invariant goes to MANUAL_RECOVERY;
 7. ACCEPTED -> APPLYING, atomic graph commit keyed by `update_event_id` (idempotent), update event
    row (§9.3 before/after + inverse patch), APPLYING -> APPLIED, `kg.update.applied` in the outbox.

A 409 publishes `kg.apply.conflict` so Module 5 revalidates on the new snapshot; the proposal is
never applied blindly. Rollback is a compensating event (§13.4); a source correction marks records
NEEDS_REVALIDATION / RETRACTED_BY_SOURCE (§14.4); nothing is ever deleted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.enums import ActorRole, ProposalStatus, ReviewTaskKind, TemporalStatus, ValidationDecision
from medevolve.domain.errors import ContractViolation
from medevolve.domain.evolution import (
    KG_APPLY_CONFLICT,
    PROVENANCE_LABELS,
    VISIBLE_STATUSES,
    ApplyConflict,
    ApplyOutcome,
    ApplyResult,
    EdgeType,
    NodeKey,
    NodeLabel,
    PatchOp,
    RecordStatus,
    RevalidationMark,
    UpdateApplied,
    UpdateEvent,
    UpdateKind,
)
from medevolve.domain.hashing import event_id_for, evolution_id_for, stable_hash
from medevolve.domain.ports import (
    AuditLog,
    Outbox,
    ProcessedEvents,
    ProposalStore,
    ReviewRepository,
    UpdateEventRepository,
    UpstreamRecords,
    ValidationRepository,
)
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref
from medevolve.domain.state_machine import APPLICABLE, check_transition
from medevolve.domain.validation import AuditEntry, ValidationResult
from medevolve.evolution.config import EvolutionPolicyConfig, StaleRevisionPolicy
from medevolve.evolution.patch_builder import (
    PatchBuilder,
    PatchConflict,
    PatchInvalid,
    assert_patch_local_only,
    inverse_patch,
    read_keys_for,
)
from medevolve.persistence.graph_memory import ALL_KEYS, GraphCommit, GraphWriteError, InMemoryGraphStore
from medevolve.validation.transitions import Clock, utc_now

S = ProposalStatus
RESUMABLE = frozenset({S.APPLYING, S.APPLY_FAILED})
_CONCEPT_REFERENCES = (EdgeType.DENOTES, EdgeType.DESCRIBES, EdgeType.ABOUT_SUBJECT, EdgeType.ABOUT_OBJECT,
                       EdgeType.CONCEPT_RELATION)


class CompensationConflict(RuntimeError):
    """A later update changed a field the rollback would restore; needs a human (§13.4)."""


@dataclass
class ReconciliationReport:
    """§13.2 step 5: ACCEPTED-but-not-APPLIED, stuck APPLYING, retryable failures, pending rollbacks."""

    finished: list[str] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    manual_recovery: list[str] = field(default_factory=list)
    compensated: list[str] = field(default_factory=list)


class KGEvolutionService:
    PROPOSAL_ACCEPTED_CONSUMER = "evolution.proposal_accepted"
    REVALIDATION_CONSUMER = "evolution.kg_revalidation"

    def __init__(
        self,
        *,
        graph: InMemoryGraphStore,
        ledger: ProposalStore,
        upstream: UpstreamRecords,
        validations: ValidationRepository,
        reviews: ReviewRepository,
        audit: AuditLog,
        events: UpdateEventRepository,
        outbox: Outbox,
        processed: ProcessedEvents | None = None,
        config: EvolutionPolicyConfig | None = None,
        clock: Clock = utc_now,
        actor_id: str = "kg-evolution-service",
    ):
        self.graph = graph
        self.ledger = ledger
        self.upstream = upstream
        self.validations = validations
        self.reviews = reviews
        self.audit = audit
        self.events = events
        self.outbox = outbox
        self.processed = processed
        self.config = config or EvolutionPolicyConfig()
        self.clock = clock
        self.actor_id = actor_id

    # ================================================================ apply

    def apply(
        self,
        proposal_id: str,
        *,
        expected_kg_revision: int,
        validation_run_id: str,
        idempotency_key: str | None = None,
        actor_id: str | None = None,
        role: ActorRole = ActorRole.KG_WRITER,
        graph_version: tuple[int, int] | None = None,
    ) -> ApplyResult:
        """`graph_version` = (t, j) of the paper when the apply is the j-th accepted action of cycle t."""
        actor = actor_id or self.actor_id
        if role is not ActorRole.KG_WRITER:
            return self._result(ApplyOutcome.FORBIDDEN, proposal_id, ["ROLE_MAY_NOT_APPLY"], role=role.value)
        proposal = self.ledger.get(proposal_id)
        if proposal is None:
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal_id, ["PROPOSAL_NOT_FOUND"])
        if self.config.require_idempotency_key and idempotency_key != proposal.idempotency_key:
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal_id, ["IDEMPOTENCY_KEY_MISMATCH"])

        # §13.2 steps 2 and 6: never write twice; finish a half-recorded apply first.
        done = self._finish_committed(proposal)
        if done is not None:
            return self._result(ApplyOutcome.ALREADY_APPLIED, proposal_id, [], update_event=done)
        if not proposal.mutates_kg:
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal_id, ["NON_MUTATING_ACTION"])
        if proposal.status not in APPLICABLE | RESUMABLE:
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal_id, ["INVALID_PROPOSAL_STATE"],
                                status=proposal.status.value)

        result = self.validations.get(validation_run_id)
        approval, codes = self._approval(proposal, result, expected_kg_revision)
        if codes:
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal_id, codes)
        assert result is not None and approval is not None

        if proposal.status is S.APPLY_FAILED and self._attempts(proposal_id) >= self.config.max_apply_attempts:
            self._move(proposal, S.MANUAL_RECOVERY, actor, "apply attempts exhausted", result.validation_run_id)
            return self._result(ApplyOutcome.FAILED, proposal_id, ["APPLY_ATTEMPTS_EXHAUSTED"])

        # §13.3 optimistic concurrency.
        conflict = self._revision_conflict(proposal, result, expected_kg_revision)
        if conflict is not None:
            return conflict
        rebased_from = expected_kg_revision if self.graph.revision != expected_kg_revision else None

        update_event_id = evolution_id_for("apply", proposal.proposal_id)
        duplicates = (
            [d for d in self.ledger.find_duplicates_of(proposal_id) if d.status is S.ACCEPTED]
            if self.config.gather_duplicate_evidence
            else []
        )
        try:
            built = PatchBuilder(self.graph.state, self.upstream).build(
                proposal, update_event_id=update_event_id, validation_run_id=result.validation_run_id,
                duplicates=duplicates,
            )
        except PatchConflict as exc:
            return self._conflict(proposal, result, exc.codes, [], detail=exc.detail)
        except PatchInvalid as exc:
            # An accepted proposal that breaks an invariant must not be retried forever (§8.3).
            if proposal.status is not S.APPLYING:
                proposal = self._move(proposal, S.APPLYING, actor, "apply: invariant check", result.validation_run_id)
            proposal = self._move(proposal, S.APPLY_FAILED, actor, f"invariant: {','.join(exc.codes)}",
                                  result.validation_run_id)
            self._move(proposal, S.MANUAL_RECOVERY, actor, f"invariant: {','.join(exc.codes)}", result.validation_run_id)
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal_id, exc.codes, **exc.detail)

        if proposal.status is not S.APPLYING:
            proposal = self._move(proposal, S.APPLYING, actor, "apply", result.validation_run_id)
        metadata = {
            "action": proposal.action.value,
            "target_ref_after": built.target_ref_after.model_dump(mode="json") if built.target_ref_after else None,
            "evidence_ids": built.evidence_ids,
            "source_ids": built.source_ids,
            "document_version_ids": built.document_version_ids,
            "validated_by": approval.actor_id,
            "validation_run_id": result.validation_run_id,
            "review_task_id": approval.review_task_id,
            "applied_by": actor,
            "actor_role": role.value,
            "rebased_from_revision": rebased_from,
            "merged_duplicate_proposal_ids": built.merged_duplicate_proposal_ids,
            "redirected_refs": built.redirected_refs,
            "cycle_index": graph_version[0] if graph_version else None,
            "cycle_step": graph_version[1] if graph_version else None,
            "reason": f"{proposal.status.value}: apply {proposal.action.value}"
            + (f" (resolved through merge: {built.redirected_refs})" if built.redirected_refs else ""),
        }
        try:
            commit, _ = self.graph.commit(
                update_event_id, built.ops, kind=UpdateKind.APPLY, expected_revision=self.graph.revision,
                proposal_id=proposal.proposal_id, committed_at=self._now(), metadata=metadata,
            )
        except (GraphWriteError, OSError) as exc:
            proposal = self._move(proposal, S.APPLY_FAILED, actor, f"graph write failed: {exc}", result.validation_run_id)
            if self._attempts(proposal_id) >= self.config.max_apply_attempts:
                self._move(proposal, S.MANUAL_RECOVERY, actor, "apply attempts exhausted", result.validation_run_id)
                return self._result(ApplyOutcome.FAILED, proposal_id, ["GRAPH_WRITE_FAILED", "APPLY_ATTEMPTS_EXHAUSTED"])
            return self._result(ApplyOutcome.FAILED, proposal_id, ["GRAPH_WRITE_FAILED"], error=str(exc))
        event = self._finish(proposal, commit)
        return self._result(ApplyOutcome.APPLIED, proposal_id, [], update_event=event)

    def handle_proposal_accepted(self, event: dict[str, Any]) -> ApplyResult | None:
        """Consumer of `proposal.accepted`. ACK (mark processed) only once the outcome is final."""
        if event.get("event_type") != "proposal.accepted":
            raise ContractViolation(f"unexpected event {event.get('event_type')!r}")
        if self.processed is not None and self.processed.is_processed(self.PROPOSAL_ACCEPTED_CONSUMER, event["event_id"]):
            return None
        result = self.apply(
            event["proposal_id"],
            expected_kg_revision=event["expected_kg_revision"],
            validation_run_id=event["validation_run_id"],
            idempotency_key=event["idempotency_key"],
        )
        if result.terminal and self.processed is not None:
            self.processed.mark_processed(self.PROPOSAL_ACCEPTED_CONSUMER, event["event_id"])
        return result

    # ================================================================ rollback (§13.4)

    def compensate(
        self,
        proposal_id: str,
        *,
        reason: str,
        actor_id: str,
        role: ActorRole = ActorRole.KG_WRITER,
        review_task_id: str | None = None,
    ) -> UpdateEvent:
        """Reverse an applied proposal with a compensating event. History and evidence stay."""
        if role not in (ActorRole.KG_WRITER, ActorRole.ADMIN):
            raise PermissionError(f"role {role} may not write the KG")
        if not reason.strip():
            raise ValueError("a rollback needs a reason (§13.4)")
        applied = self.events.apply_event_for(proposal_id)
        if applied is None:
            raise ContractViolation(f"{proposal_id} has no applied update to compensate")
        existing = [
            e for e in self.events.for_proposal(proposal_id)
            if e.kind is UpdateKind.COMPENSATION and e.compensates_update_event_id == applied.update_event_id
        ]
        if existing:
            return existing[0]

        state = self.graph.state
        for op in applied.patch:
            if op.created or op.op == "ENSURE_NODE" or op.before is None:
                continue
            if op.edge is not None and op.edge.source.label in PROVENANCE_LABELS:
                continue
            current = state.node(op.node) if op.node is not None else state.edge(op.edge)  # type: ignore[arg-type]
            changed = sorted(k for k, v in op.props.items() if (current or {}).get(k) != v)
            if changed:
                raise CompensationConflict(f"{proposal_id}: {changed} changed after the update; resolve manually")
        update_event_id = evolution_id_for("compensate", applied.update_event_id)
        ops = inverse_patch(applied.patch)
        ops += self._dependents_of_retired(ops, applied.update_event_id, RecordStatus.NEEDS_REVALIDATION,
                                           f"rollback of {applied.update_event_id}", update_event_id)
        assert_patch_local_only([o for o in ops if o.op == "CREATE_NODE"])
        commit, _ = self.graph.commit(
            update_event_id, ops, kind=UpdateKind.COMPENSATION, expected_revision=self.graph.revision,
            proposal_id=proposal_id, committed_at=self._now(),
        )
        event = UpdateEvent(
            update_event_id=update_event_id,
            kind=UpdateKind.COMPENSATION,
            proposal_id=proposal_id,
            action="COMPENSATE",
            graph_revision_before=commit.revision_before,
            graph_revision_after=commit.revision_after,
            target_ref_after=applied.target_ref_after,
            patch=list(commit.ops),
            inverse_patch=inverse_patch(commit.ops),
            evidence_ids=applied.evidence_ids,
            source_ids=applied.source_ids,
            document_version_ids=applied.document_version_ids,
            review_task_id=review_task_id,
            applied_by=actor_id,
            actor_role=role,
            idempotency_key=stable_hash(["compensate", applied.update_event_id]),
            model_config_hash=applied.model_config_hash,
            mesh_snapshot_id=commit.mesh_snapshot_id,
            compensates_update_event_id=applied.update_event_id,
            reason=reason,
            writer_version=self.config.writer_version,
            policy_version=self.config.policy_version,
            applied_at=commit.committed_at or self._now(),
        )
        event, _ = self.events.save(event)
        self._publish(event)
        return event

    def compensate_from_review(self, review_task_id: str, *, actor_id: str | None = None) -> UpdateEvent:
        """A post-accept audit rejected an already-applied proposal (`requires_compensation`, Module 5)."""
        task = self.reviews.get(review_task_id)
        if task is None:
            raise KeyError(review_task_id)
        if not task.requires_compensation:
            raise ContractViolation(f"review task {review_task_id} does not require compensation")
        return self.compensate(
            task.proposal_id,
            reason=f"post-accept audit rejected by {task.decided_by}: {task.decision_reason}",
            actor_id=actor_id or self.actor_id,
            review_task_id=review_task_id,
        )

    # ================================================================ temporal validity (§14.4)

    def handle_revalidation_requested(self, event: dict[str, Any]) -> RevalidationMark:
        """Consumer of `kg.revalidation.requested` (Module 5): mark, never delete."""
        if event.get("event_type") != "kg.revalidation.requested":
            raise ContractViolation(f"unexpected event {event.get('event_type')!r}")
        temporal = TemporalStatus(event["temporal_status"])
        proposal_id = event["proposal_id"]
        if self.processed is not None and self.processed.is_processed(self.REVALIDATION_CONSUMER, event["event_id"]):
            return RevalidationMark(proposal_id=proposal_id, temporal_status=temporal, codes=["DUPLICATE_DELIVERY"])
        proposal = self.ledger.get(proposal_id)
        if proposal is not None:
            self._finish_committed(proposal)
        applied = self.events.apply_event_for(proposal_id)
        if applied is None:
            if proposal is not None and proposal.status is S.APPLYING:
                # Not ACKed: redelivery after the apply finishes will mark it.
                return RevalidationMark(proposal_id=proposal_id, temporal_status=temporal, deferred=True,
                                        codes=["APPLY_IN_PROGRESS"])
            self._ack(self.REVALIDATION_CONSUMER, event["event_id"])
            return RevalidationMark(proposal_id=proposal_id, temporal_status=temporal, codes=["NOT_APPLIED"])

        update_event_id = evolution_id_for("revalidate", event["event_id"], proposal_id)
        stored = self.events.get(update_event_id)
        if stored is not None:
            self._ack(self.REVALIDATION_CONSUMER, event["event_id"])
            return RevalidationMark(proposal_id=proposal_id, temporal_status=temporal, update_event=stored)

        version_id = event["document_version_id"]
        # The document event that caused it (§14.4), not the intermediate request.
        trigger = event.get("trigger_event_id") or event["event_id"]
        ops = self._revalidation_ops(applied, version_id, temporal, trigger, update_event_id)
        if not ops:
            self._ack(self.REVALIDATION_CONSUMER, event["event_id"])
            return RevalidationMark(proposal_id=proposal_id, temporal_status=temporal, codes=["NOTHING_TO_MARK"])
        commit, _ = self.graph.commit(
            update_event_id, ops, kind=UpdateKind.STATUS_CHANGE, expected_revision=self.graph.revision,
            proposal_id=proposal_id, committed_at=self._now(),
        )
        mark = UpdateEvent(
            update_event_id=update_event_id,
            kind=UpdateKind.STATUS_CHANGE,
            proposal_id=proposal_id,
            action="RETRACT" if temporal is TemporalStatus.RETRACTED_BY_SOURCE else "REVALIDATE",
            graph_revision_before=commit.revision_before,
            graph_revision_after=commit.revision_after,
            target_ref_after=applied.target_ref_after,
            patch=list(commit.ops),
            inverse_patch=inverse_patch(commit.ops),
            evidence_ids=applied.evidence_ids,
            source_ids=applied.source_ids,
            document_version_ids=[version_id],
            applied_by=self.actor_id,
            actor_role=ActorRole.KG_WRITER,
            idempotency_key=stable_hash(["revalidate", event["event_id"], proposal_id]),
            model_config_hash=applied.model_config_hash,
            mesh_snapshot_id=commit.mesh_snapshot_id,
            trigger_event_id=trigger,
            reason=f"document version {version_id} is {temporal.value} (request {event['event_id']})",
            writer_version=self.config.writer_version,
            policy_version=self.config.policy_version,
            applied_at=commit.committed_at or self._now(),
        )
        mark, _ = self.events.save(mark)
        self._publish(mark)
        self._ack(self.REVALIDATION_CONSUMER, event["event_id"])
        return RevalidationMark(proposal_id=proposal_id, temporal_status=temporal, update_event=mark)

    # ================================================================ reconciliation (§13.2 step 5)

    def reconcile(self) -> ReconciliationReport:
        report = ReconciliationReport()
        candidates = [
            p for status in (S.APPLYING, S.APPLY_FAILED, S.ACCEPTED, S.APPROVED_BY_HUMAN)
            for p in self.ledger.find_by_status(status)
        ]
        for proposal in candidates:
            if not proposal.mutates_kg:
                continue
            if self._finish_committed(proposal) is not None:
                report.finished.append(proposal.proposal_id)
                continue
            latest = self.validations.latest_for(proposal.proposal_id)
            if latest is None:
                continue
            out = self.apply(
                proposal.proposal_id, expected_kg_revision=latest.kg_revision_validated,
                validation_run_id=latest.validation_run_id, idempotency_key=proposal.idempotency_key,
            )
            bucket = {
                ApplyOutcome.APPLIED: report.applied,
                ApplyOutcome.ALREADY_APPLIED: report.finished,
                ApplyOutcome.CONFLICT: report.conflicts,
            }.get(out.outcome, report.failed)
            bucket.append(proposal.proposal_id)
            if self.ledger.get(proposal.proposal_id).status is S.MANUAL_RECOVERY:  # type: ignore[union-attr]
                report.manual_recovery.append(proposal.proposal_id)
        for proposal in self.ledger.find_by_status(S.APPLIED):
            for task in self.reviews.for_proposal(proposal.proposal_id):
                if task.requires_compensation and task.kind is ReviewTaskKind.POST_ACCEPT_AUDIT:
                    applied = self.events.apply_event_for(proposal.proposal_id)
                    already = applied is not None and any(
                        e.kind is UpdateKind.COMPENSATION for e in self.events.for_proposal(proposal.proposal_id)
                    )
                    if not already:
                        self.compensate_from_review(task.review_task_id)
                        report.compensated.append(proposal.proposal_id)
        return report

    # ================================================================ internals

    def _now(self) -> str:
        return self.clock().isoformat()

    def _result(self, outcome: ApplyOutcome, proposal_id: str, codes: list[str], *,
                update_event: UpdateEvent | None = None, **detail: Any) -> ApplyResult:
        return ApplyResult(outcome=outcome, proposal_id=proposal_id, codes=codes, update_event=update_event,
                           current_kg_revision=self.graph.revision, detail=detail)

    def _ack(self, consumer: str, event_id: str) -> None:
        if self.processed is not None:
            self.processed.mark_processed(consumer, event_id)

    def _attempts(self, proposal_id: str) -> int:
        return sum(1 for e in self.audit.for_proposal(proposal_id) if e.to_status is S.APPLY_FAILED)

    def _move(self, proposal: UpdateProposal, target: ProposalStatus, actor: str, reason: str,
              validation_run_id: str | None) -> UpdateProposal:
        current = proposal.status
        check_transition(current, target, ActorRole.KG_WRITER)
        attempt = sum(1 for e in self.audit.for_proposal(proposal.proposal_id) if e.to_status is target)
        proposal = self.ledger.compare_and_set_status(proposal.proposal_id, current, target)
        self.audit.append(
            AuditEntry(
                audit_id=evolution_id_for("audit", proposal.proposal_id, current.value, target.value,
                                          validation_run_id or "", str(attempt)),
                proposal_id=proposal.proposal_id,
                from_status=current,
                to_status=target,
                actor_id=actor,
                actor_role=ActorRole.KG_WRITER,
                reason=reason,
                validation_run_id=validation_run_id,
                at=self._now(),
            )
        )
        return proposal

    def _approval(
        self, proposal: UpdateProposal, result: ValidationResult | None, expected: int
    ) -> tuple[AuditEntry | None, list[str]]:
        """§21.3: the ValidationResult belongs to this proposal, policy and KG revision, and approved it."""
        if result is None:
            return None, ["VALIDATION_RUN_NOT_FOUND"]
        if result.proposal_id != proposal.proposal_id or result.proposal_idempotency_key != proposal.idempotency_key:
            return None, ["VALIDATION_RUN_MISMATCH"]
        latest = self.validations.latest_for(proposal.proposal_id)
        if latest is None or latest.validation_run_id != result.validation_run_id:
            # A newer run exists (e.g. after a 409); its own proposal.accepted event will follow.
            return None, ["STALE_VALIDATION_RUN"]
        if result.kg_revision_validated != expected:
            return None, ["VALIDATION_REVISION_MISMATCH"]
        if result.mesh_snapshot_id != proposal.mesh_snapshot_id:
            return None, ["VALIDATION_MESH_SNAPSHOT_MISMATCH"]
        approvals = [
            e for e in self.audit.for_proposal(proposal.proposal_id)
            if e.validation_run_id == result.validation_run_id and e.to_status in APPLICABLE
        ]
        if not approvals:
            return None, ["NO_APPROVAL_FOR_VALIDATION_RUN"]
        approval = approvals[-1]
        if approval.to_status is S.ACCEPTED and result.decision is not ValidationDecision.ACCEPTED:
            return None, ["VALIDATION_DID_NOT_ACCEPT"]
        return approval, []

    def _revision_conflict(self, proposal: UpdateProposal, result: ValidationResult, expected: int) -> ApplyResult | None:
        current = self.graph.revision
        if self.graph.mesh_snapshot_id != proposal.mesh_snapshot_id:
            return self._conflict(proposal, result, ["MESH_SNAPSHOT_CHANGED"], [])
        if current < expected:
            return self._result(ApplyOutcome.UNPROCESSABLE, proposal.proposal_id, ["EXPECTED_REVISION_AHEAD_OF_GRAPH"])
        if current == expected:
            return None
        if self.config.stale_revision_policy is StaleRevisionPolicy.STRICT:
            return self._conflict(proposal, result, ["STALE_KG_REVISION"], [])
        written: set[str] = set()
        for commit in self.graph.commits_since(expected):
            written |= commit.footprint
        read = read_keys_for(proposal)
        overlap = sorted(read & written) if ALL_KEYS not in written else [ALL_KEYS]
        if overlap:
            return self._conflict(proposal, result, ["STALE_KG_REVISION"], overlap)
        return None

    def _conflict(self, proposal: UpdateProposal, result: ValidationResult, codes: list[str],
                  overlap: list[str], detail: dict[str, Any] | None = None) -> ApplyResult:
        msg = ApplyConflict(
            event_id=event_id_for(KG_APPLY_CONFLICT, f"{proposal.proposal_id}:{result.validation_run_id}:{self.graph.revision}"),
            proposal_id=proposal.proposal_id,
            validation_run_id=result.validation_run_id,
            expected_kg_revision=result.kg_revision_validated,
            current_kg_revision=self.graph.revision,
            mesh_snapshot_id=self.graph.mesh_snapshot_id,
            codes=codes,
            overlapping_keys=overlap,
        )
        self.outbox.enqueue(msg.event_type, proposal.proposal_id, msg.model_dump(mode="json"))
        return self._result(ApplyOutcome.CONFLICT, proposal.proposal_id, codes, overlapping_keys=overlap,
                            **(detail or {}))

    def _event_from_commit(self, proposal: UpdateProposal, commit: GraphCommit) -> UpdateEvent:
        m = commit.metadata
        return UpdateEvent(
            update_event_id=commit.update_event_id,
            kind=UpdateKind.APPLY,
            proposal_id=proposal.proposal_id,
            action=m["action"],
            graph_revision_before=commit.revision_before,
            graph_revision_after=commit.revision_after,
            target_ref_after=Ref.model_validate(m["target_ref_after"]) if m.get("target_ref_after") else None,
            patch=list(commit.ops),
            inverse_patch=inverse_patch(commit.ops),
            evidence_ids=m["evidence_ids"],
            source_ids=m["source_ids"],
            document_version_ids=m["document_version_ids"],
            validated_by=m["validated_by"],
            validation_run_id=m["validation_run_id"],
            review_task_id=m.get("review_task_id"),
            applied_by=m["applied_by"],
            actor_role=ActorRole(m["actor_role"]),
            idempotency_key=proposal.idempotency_key,
            model_config_hash=proposal.model_metadata.config_hash,
            mesh_snapshot_id=commit.mesh_snapshot_id,
            rebased_from_revision=m.get("rebased_from_revision"),
            merged_duplicate_proposal_ids=m.get("merged_duplicate_proposal_ids", []),
            cycle_index=m.get("cycle_index"),
            cycle_step=m.get("cycle_step"),
            reason=m.get("reason", ""),
            writer_version=self.config.writer_version,
            policy_version=self.config.policy_version,
            applied_at=commit.committed_at or self._now(),
        )

    def _finish(self, proposal: UpdateProposal, commit: GraphCommit) -> UpdateEvent:
        """SoR row + APPLIED + outbox. Each step is idempotent, so a crash anywhere can be resumed."""
        event, _ = self.events.save(self._event_from_commit(proposal, commit))
        proposal = self.ledger.get(proposal.proposal_id) or proposal
        if proposal.status is S.APPLY_FAILED:
            proposal = self._move(proposal, S.APPLYING, self.actor_id, "reconcile: graph commit found",
                                  event.validation_run_id)
        if proposal.status is S.APPLYING:
            self._move(proposal, S.APPLIED, event.applied_by, f"applied r{event.graph_revision_after}",
                       event.validation_run_id)
        self._publish(event)
        return event

    def _finish_committed(self, proposal: UpdateProposal) -> UpdateEvent | None:
        commit = self.graph.apply_commit_for(proposal.proposal_id)
        if commit is None:
            return None
        stored = self.events.apply_event_for(proposal.proposal_id)
        if stored is not None and proposal.status is S.APPLIED:
            return stored
        return self._finish(proposal, commit)

    def _publish(self, event: UpdateEvent) -> None:
        msg = UpdateApplied.from_event(event)
        self.outbox.enqueue(msg.event_type, event.update_event_id, msg.model_dump(mode="json"))

    # -------------------------------------------------------------- marking helpers

    def _dependents_of_retired(self, ops: list[PatchOp], own_event_id: str, status: RecordStatus, reason: str,
                               update_event_id: str) -> list[PatchOp]:
        """§13.4: records referencing a retired concept go to NEEDS_REVALIDATION (not remapped)."""
        state = self.graph.state
        retired = [
            op.node for op in ops
            if op.node is not None and op.node.label is NodeLabel.LOCAL_CONCEPT
            and op.props.get("record_status") not in {s.value for s in VISIBLE_STATUSES}
        ]
        touched = {o.target_key() for o in ops}
        out: list[PatchOp] = []
        flag = {"record_status": status.value, "revalidation_reason": reason, "flagged_by_update_event_id": update_event_id}
        for concept in retired:
            # A typed relation hanging off the retired concept is itself a statement about it.
            for ekey, eprops in state.iter_edges(types=[EdgeType.CONCEPT_RELATION], source=concept):
                if (eprops.get("update_event_id") != own_event_id and eprops.get("record_status") == RecordStatus.ACTIVE
                        and ekey.key() not in touched):
                    out.append(PatchOp(op="SET_EDGE_PROPS", edge=ekey, props=flag))
                    touched.add(ekey.key())
            for ekey, eprops in state.iter_edges(types=_CONCEPT_REFERENCES, target=concept):
                if eprops.get("update_event_id") == own_event_id or eprops.get("record_status") != RecordStatus.ACTIVE:
                    continue
                if ekey.type in (EdgeType.DENOTES, EdgeType.CONCEPT_RELATION):
                    if ekey.key() not in touched:
                        out.append(PatchOp(op="SET_EDGE_PROPS", edge=ekey, props=flag))
                        touched.add(ekey.key())
                elif ekey.source.key() not in touched and (state.node(ekey.source) or {}).get(
                    "record_status"
                ) == RecordStatus.ACTIVE:
                    out.append(PatchOp(op="SET_NODE_PROPS", node=ekey.source, props=flag))
                    touched.add(ekey.source.key())
        return out

    def _revalidation_ops(self, applied: UpdateEvent, version_id: str, temporal: TemporalStatus,
                          trigger: str, update_event_id: str) -> list[PatchOp]:
        state = self.graph.state
        retracted = temporal is TemporalStatus.RETRACTED_BY_SOURCE
        ops: list[PatchOp] = []
        for op in applied.patch:
            if not op.created or op.op == "ENSURE_NODE":
                continue
            if op.edge is not None and op.edge.source.label in PROVENANCE_LABELS:
                continue
            current = state.node(op.node) if op.node is not None else state.edge(op.edge)  # type: ignore[arg-type]
            # A record already flagged NEEDS_REVALIDATION (e.g. because a concept it hangs off was
            # retracted first) can still be escalated to RETRACTED_BY_SOURCE by its own evidence.
            if not current or current.get("record_status") not in (RecordStatus.ACTIVE, RecordStatus.NEEDS_REVALIDATION):
                continue
            status = RecordStatus.NEEDS_REVALIDATION
            evidence_of_record = current.get("evidence_ids") or applied.evidence_ids
            other_support = any(
                (state.node(NodeKey(label=NodeLabel.EVIDENCE, id=e)) or {}).get("document_version_id") not in (None, version_id)
                for e in evidence_of_record
            )
            if op.edge is not None and op.edge.target.label is NodeLabel.EVIDENCE:
                # An evidence link of the changed version: the link itself is what lost validity.
                ev = state.node(op.edge.target) or {}
                if ev.get("document_version_id") != version_id:
                    continue
                status = RecordStatus.RETRACTED_BY_SOURCE if retracted else RecordStatus.NEEDS_REVALIDATION
            elif retracted and not other_support:
                status = RecordStatus.RETRACTED_BY_SOURCE
            if current.get("record_status") == status.value:
                continue
            props = {"record_status": status.value, "revalidation_reason": temporal.value,
                     "flagged_by_update_event_id": update_event_id, "trigger_event_id": trigger}
            ops.append(PatchOp(op="SET_NODE_PROPS" if op.node else "SET_EDGE_PROPS", node=op.node, edge=op.edge,
                               props=props))
        # Evidence/version validity (provenance is updated, never removed).
        validity = "RETRACTED_BY_SOURCE" if retracted else "SUPERSEDED"
        dv = NodeKey(label=NodeLabel.DOCUMENT_VERSION, id=version_id)
        if (state.node(dv) or {}).get("validity_status") not in (None, validity):
            ops.append(PatchOp(op="SET_NODE_PROPS", node=dv, props={"validity_status": validity}))
        for eid in applied.evidence_ids:
            ev = NodeKey(label=NodeLabel.EVIDENCE, id=eid)
            props = state.node(ev) or {}
            if props.get("document_version_id") == version_id and props.get("validity_status") != validity:
                ops.append(PatchOp(op="SET_NODE_PROPS", node=ev, props={"validity_status": validity}))
        ops += self._dependents_of_retired(ops, applied.update_event_id, RecordStatus.NEEDS_REVALIDATION,
                                           f"{temporal.value}: {version_id}", update_event_id)
        return ops

