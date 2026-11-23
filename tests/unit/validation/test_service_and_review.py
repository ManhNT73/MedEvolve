"""Status machine, idempotency, human review, audit sampling and temporal revalidation (§8.3, §8.5, §12.4, §13, §14.4)."""

import pytest
from builders import (
    DENGUE,
    FEVER,
    KG_REVISION,
    ExtractionBuilder,
    FakeChat,
    Pipeline,
    alignment,
    auto_accept_config,
    judge_reply,
    kg_snapshot,
    one,
)

from medevolve.domain.enums import (
    ActorRole,
    ProposalStatus,
    ReviewDecision,
    ReviewTaskKind,
    ReviewTaskStatus,
    UpdateAction,
    ValidationDecision,
)
from medevolve.domain.errors import ReviewConflict
from medevolve.domain.state_machine import InvalidTransition, check_transition
from medevolve.validation import JudgeConfig, LLMSemanticJudge

S = ProposalStatus
CLINICIAN = dict(reviewer_id="dr_a", role=ActorRole.CLINICAL_REVIEWER)


def _doc(pl: Pipeline, predicate="TREATMENT_CONTEXT"):
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SIGN_OR_SYMPTOM")
    ext.mention("m3", "sốt siêu vi")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    ext.claim("c1", "m1", predicate, "m2")
    return pl.enrich(ext, [
        alignment("m1", "EXACT", DENGUE),
        alignment("m2", "EXACT", FEVER),
        alignment("m3", "AMBIGUOUS", None, candidates=[
            {"target_uri": DENGUE, "retrieval_score": 0.8, "semantic_relation": "RELATED", "method": "embedding"}]),
    ])


def _lexical(result):
    """The ENRICH_LEXICAL for mention m1 (the doc also yields one for m2)."""
    return next(p for p in result.proposals if p.action is UpdateAction.ENRICH_LEXICAL and p.subject_ref.id == "m1")


def _snapshot(pl: Pipeline):
    return (
        {p.proposal_id: p.status for p in pl.ledger.all()},
        [e["payload"]["event_id"] for e in pl.outbox.events],
        len(pl.validations), len(pl.reviews), len(pl.audit.entries),
    )


# ------------------------------------------------------- state machine


@pytest.mark.parametrize("current, new, role", [
    (S.READY_FOR_VALIDATION, S.APPLIED, ActorRole.VALIDATOR_SERVICE),
    (S.READY_FOR_VALIDATION, S.ACCEPTED, ActorRole.CLINICAL_REVIEWER),
    (S.PENDING_REVIEW, S.APPROVED_BY_HUMAN, ActorRole.VALIDATOR_SERVICE),
    (S.ACCEPTED, S.APPLIED, ActorRole.KG_WRITER),
    (S.APPLIED, S.REJECTED, ActorRole.ADMIN),
    (S.REJECTED, S.ACCEPTED, ActorRole.CLINICAL_REVIEWER),
])
def test_invalid_moves_and_roles_are_refused(current, new, role):
    with pytest.raises(InvalidTransition):
        check_transition(current, new, role)


def test_spec_path_is_allowed():
    for current, new, role in [
        (S.DRAFT, S.READY_FOR_VALIDATION, ActorRole.AGENT_WORKER),
        (S.READY_FOR_VALIDATION, S.PENDING_REVIEW, ActorRole.VALIDATOR_SERVICE),
        (S.PENDING_REVIEW, S.APPROVED_BY_HUMAN, ActorRole.CLINICAL_REVIEWER),
        (S.APPROVED_BY_HUMAN, S.APPLYING, ActorRole.KG_WRITER),
        (S.APPLYING, S.APPLY_FAILED, ActorRole.KG_WRITER),
        (S.APPLY_FAILED, S.MANUAL_RECOVERY, ActorRole.KG_WRITER),
    ]:
        check_transition(current, new, role)


# ---------------------------------------------------------- idempotency


def test_repeated_validation_and_redelivery_create_nothing_new():
    """E2E-04 at Module 5: same inputs -> same runs, no duplicate events/tasks/audit entries."""
    pl = Pipeline()
    _doc(pl)
    first = pl.validate_all()
    before = _snapshot(pl)
    for out in first:
        if out.proposal.status in (S.PENDING_REVIEW, S.NEEDS_MORE_EVIDENCE, S.ACCEPTED):
            again = pl.validator().validate(out.proposal.proposal_id)
            assert again.replayed and again.result.validation_run_id == out.result.validation_run_id
    for event in pl.events("proposal.created"):
        assert pl.validator().handle_proposal_created(event) is None
    assert _snapshot(pl) == before


def test_proposal_created_consumer_validates_once():
    pl = Pipeline()
    _doc(pl)
    events = pl.events("proposal.created")
    outcomes = [pl.validator().handle_proposal_created(e) for e in events + events]
    assert sum(o is not None for o in outcomes) == len(events)
    assert pl.ledger.find_by_status(S.READY_FOR_VALIDATION) == []


def test_non_mutating_proposals_keep_their_meaning():
    pl = Pipeline()
    result = _doc(pl, predicate="HAS_SYMPTOM")
    pl.validate_all()
    assert pl.status_of(one(result, UpdateAction.HUMAN_REVIEW).proposal_id) is S.PENDING_REVIEW
    accepted_ids = {e["proposal_id"] for e in pl.events("proposal.accepted")}
    assert one(result, UpdateAction.HUMAN_REVIEW).proposal_id not in accepted_ids


def test_unknown_or_terminal_proposals_cannot_be_validated():
    pl = Pipeline()
    p = _lexical(_doc(pl))
    with pytest.raises(KeyError):
        pl.validator().validate("nope")
    pl.ledger.set_status(p.proposal_id, S.APPLIED)
    with pytest.raises(InvalidTransition):
        pl.validator().validate(p.proposal_id)


# -------------------------------------------------------------- review


def test_reviewer_approval_releases_a_high_risk_claim():
    """E2E-03 + §8.3: PENDING_REVIEW -> APPROVED_BY_HUMAN -> proposal.accepted for Module 6."""
    pl = Pipeline()
    claim = one(_doc(pl), UpdateAction.ENRICH_CLAIM)
    out = pl.validator().validate(claim.proposal_id)
    task = out.review_task
    assert task.kind is ReviewTaskKind.PRE_APPLY and task in pl.reviewer().queue()

    decided = pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.APPROVE, reason="Đúng nguồn.",
                                   label_corrections={"predicate": "TREATMENT_CONTEXT"}, **CLINICIAN)
    assert decided.status is ReviewTaskStatus.DECIDED and decided.label_corrections
    assert pl.status_of(claim.proposal_id) is S.APPROVED_BY_HUMAN
    [event] = [e for e in pl.events("proposal.accepted") if e["proposal_id"] == claim.proposal_id]
    assert event["status"] == "APPROVED_BY_HUMAN" and event["review_task_id"] == task.review_task_id
    entry = pl.audit.for_proposal(claim.proposal_id)[-1]
    assert (entry.actor_id, entry.actor_role, entry.to_status) == ("dr_a", ActorRole.CLINICAL_REVIEWER,
                                                                  S.APPROVED_BY_HUMAN)
    # Same decision again: no-op. A different one: conflict.
    assert pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.APPROVE, reason="x", **CLINICIAN) == decided
    with pytest.raises(ReviewConflict):
        pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.REJECT, reason="x", **CLINICIAN)


def test_review_permissions_and_reason_are_enforced():
    pl = Pipeline()
    claim = one(_doc(pl), UpdateAction.ENRICH_CLAIM)
    task = pl.validator().validate(claim.proposal_id).review_task
    with pytest.raises(PermissionError):
        pl.reviewer().decide(task.review_task_id, reviewer_id="svc", role=ActorRole.VALIDATOR_SERVICE,
                             decision=ReviewDecision.APPROVE, reason="x")
    with pytest.raises(ValueError):
        pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.APPROVE, reason="  ", **CLINICIAN)
    pl.reviews.replace(task.model_copy(update={"assigned_reviewer_id": "dr_b"}))
    with pytest.raises(PermissionError):
        pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.APPROVE, reason="x", **CLINICIAN)
    pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.REJECT, reason="Sai ngữ cảnh.",
                         reviewer_id="dr_b", role=ActorRole.CLINICAL_REVIEWER)
    assert pl.status_of(claim.proposal_id) is S.REJECTED_BY_HUMAN
    assert not [e for e in pl.events("proposal.accepted") if e["proposal_id"] == claim.proposal_id]


def test_reopen_is_allowed_only_for_judge_rejections():
    judge = LLMSemanticJudge(FakeChat(judge_reply("REFUTES")), JudgeConfig(kind="llm", model="judge-x"))
    pl = Pipeline(judge=judge)
    claim = one(_doc(pl), UpdateAction.ENRICH_CLAIM)
    assert pl.validator().validate(claim.proposal_id).result.decision is ValidationDecision.REJECTED
    task = pl.reviewer().reopen(claim.proposal_id, actor_id="dr_a", role=ActorRole.CLINICAL_REVIEWER,
                                reason="Judge misread the Vietnamese negation.")
    assert pl.status_of(claim.proposal_id) is S.PENDING_REVIEW and "REOPENED_BY_HUMAN" in task.reasons
    pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.APPROVE, reason="Có hỗ trợ.", **CLINICIAN)
    assert pl.status_of(claim.proposal_id) is S.APPROVED_BY_HUMAN
    moves = [(e.from_status, e.to_status) for e in pl.audit.for_proposal(claim.proposal_id)]
    assert moves == [(S.READY_FOR_VALIDATION, S.REJECTED), (S.REJECTED, S.PENDING_REVIEW),
                     (S.PENDING_REVIEW, S.APPROVED_BY_HUMAN)]

    # Evidence-span failures are invariants, not opinions.
    pl2 = Pipeline()
    lexical = _lexical(_doc(pl2))
    pl2.upstream._chunks.clear()
    pl2.validator().validate(lexical.proposal_id)
    with pytest.raises(ReviewConflict):
        pl2.reviewer().reopen(lexical.proposal_id, actor_id="dr_a", role=ActorRole.CLINICAL_REVIEWER, reason="x")


def test_new_validation_run_supersedes_the_open_review_task():
    pl = Pipeline()
    claim = one(_doc(pl), UpdateAction.ENRICH_CLAIM)
    old = pl.validator().validate(claim.proposal_id).review_task
    new = pl.validator(kg=kg_snapshot(revision=KG_REVISION + 1)).validate(claim.proposal_id).review_task
    assert new.review_task_id != old.review_task_id
    assert pl.reviews.get(old.review_task_id).status is ReviewTaskStatus.SUPERSEDED
    with pytest.raises(ReviewConflict):
        pl.reviewer().decide(old.review_task_id, decision=ReviewDecision.APPROVE, reason="x", **CLINICIAN)


# ------------------------------------------------- revalidation (§13.3)


def test_accepted_proposal_revalidated_at_newer_revision_gets_new_expected_revision():
    pl = Pipeline()
    lexical = _lexical(_doc(pl))
    pl.validator().validate(lexical.proposal_id)
    out = pl.validator(kg=kg_snapshot(revision=KG_REVISION + 3)).validate(lexical.proposal_id, reason="apply.409")
    assert out.proposal.status is S.ACCEPTED and not out.replayed
    revisions = [e["expected_kg_revision"] for e in pl.events("proposal.accepted")
                 if e["proposal_id"] == lexical.proposal_id]
    assert revisions == [KG_REVISION, KG_REVISION + 3]


def test_human_approval_survives_revalidation_only_without_new_issues():
    pl = Pipeline()
    claim = one(_doc(pl), UpdateAction.ENRICH_CLAIM)
    task = pl.validator().validate(claim.proposal_id).review_task
    pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.APPROVE, reason="ok", **CLINICIAN)

    calm = pl.validator(kg=kg_snapshot(revision=KG_REVISION + 1)).validate(claim.proposal_id)
    assert calm.proposal.status is S.APPROVED_BY_HUMAN

    conflicting = kg_snapshot(revision=KG_REVISION + 2, claims=[{
        "claim_id": "claim_kg", "subject": DENGUE, "predicate": "TREATMENT_CONTEXT", "object": FEVER,
        "polarity": "NEGATIVE", "qualifiers": {}}])
    out = pl.validator(kg=conflicting).validate(claim.proposal_id)
    assert out.proposal.status is S.PENDING_REVIEW
    assert "NEW_CONFLICT_IN_KG" in out.result.review_reasons


# ------------------------------------------------------- audit sampling


def test_auto_accepted_proposals_are_sampled_for_audit():
    pl = Pipeline(validation_config=auto_accept_config(audit_sample_rate=1.0))
    lexical = _lexical(_doc(pl))
    out = pl.validator().validate(lexical.proposal_id)
    assert out.proposal.status is S.ACCEPTED and out.result.audit_sample
    assert out.audit_task.kind is ReviewTaskKind.POST_ACCEPT_AUDIT
    assert len(pl.events("proposal.accepted")) == 1  # the audit does not block apply

    pl.ledger.set_status(lexical.proposal_id, S.APPLIED)  # Module 6 applied it meanwhile
    decided = pl.reviewer().decide(out.audit_task.review_task_id, decision=ReviewDecision.REJECT,
                                   reason="Sai thuật ngữ.", **CLINICIAN)
    assert decided.requires_compensation and pl.status_of(lexical.proposal_id) is S.APPLIED

    none_sampled = Pipeline(validation_config=auto_accept_config(audit_sample_rate=0.0))
    lex2 = _lexical(_doc(none_sampled))
    assert none_sampled.validator().validate(lex2.proposal_id).audit_task is None


# ----------------------------------------------------- temporal (§14.4)


def _superseded_event(event_id="evt_sup_1"):
    return {"event_type": "document.version.superseded", "schema_version": "1.0", "event_id": event_id,
            "source_id": "src_test", "document_id": "doc_dv_001", "previous_document_version_id": "dv_001",
            "document_version_id": "dv_002", "change_reason": "SOURCE_CHANGE"}


def test_source_correction_revalidates_open_proposals_and_flags_applied_ones():
    pl = Pipeline()
    result = _doc(pl)
    pl.validate_all()
    claim, lexical = one(result, UpdateAction.ENRICH_CLAIM), _lexical(result)
    old_task = pl.reviews.for_proposal(claim.proposal_id)[0]
    pl.ledger.set_status(lexical.proposal_id, S.APPLIED)

    pl.upstream.set_version_status("dv_001", "SUPERSEDED", superseded_by="dv_002")
    out = pl.validator().on_document_event(_superseded_event())
    assert pl.status_of(claim.proposal_id) is S.NEEDS_MORE_EVIDENCE
    assert pl.reviews.get(old_task.review_task_id).status is ReviewTaskStatus.SUPERSEDED
    assert lexical.proposal_id in out.kg_revalidation_requested
    [req] = pl.events("kg.revalidation.requested")
    assert req["temporal_status"] == "SUPERSEDED" and req["proposal_id"] == lexical.proposal_id

    before = _snapshot(pl)
    again = pl.validator().on_document_event(_superseded_event())  # redelivery
    assert again.revalidated == [] and _snapshot(pl) == before


def test_source_removal_rejects_pending_proposals():
    pl = Pipeline()
    claim = one(_doc(pl), UpdateAction.ENRICH_CLAIM)
    pl.validate_all()
    pl.upstream.set_version_status("dv_001", "SOURCE_REMOVED")
    pl.validator().on_document_event({"event_type": "document.source_removed", "event_id": "evt_rm",
                                      "document_version_id": "dv_001"})
    assert pl.status_of(claim.proposal_id) is S.REJECTED
    latest = pl.validations.latest_for(claim.proposal_id)
    assert latest.checks.temporal_status.value == "RETRACTED_BY_SOURCE"
