"""Local-layer updates (§9.5), rollback (§13.4) and source corrections (§14.4) in the graph projection."""

import pytest
from builders import (
    DENGUE,
    FEVER,
    KG_REVISION,
    BASE_KG,
    CLINICIAN,
    EvolutionPipeline,
    ExtractionBuilder,
    alignment,
    auto_accept_config,
    one,
)

from medevolve.domain.enums import ProposalStatus, RefKind, ReviewDecision, UpdateAction
from medevolve.domain.errors import ContractViolation
from medevolve.domain.evolution import ApplyOutcome, EdgeKey, EdgeType, NodeKey, NodeLabel, UpdateKind
from medevolve.domain.refs import Ref
from medevolve.evolution import GraphQueries

S = ProposalStatus
LC_A = "MEDE:LC:11111111-1111-4111-8111-111111111111"
LC_B = "MEDE:LC:22222222-2222-4222-8222-222222222222"


def _node(pl, label, nid):
    return pl.graph.state.node(NodeKey(label=label, id=nid))


def _applied(results, proposal_id):
    return next(r for r in results if r.proposal_id == proposal_id)


# ------------------------------------------------------------------ provisional concepts (Scenario B)


def _nil_doc():
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    ext.description("d1", "m1", "Mô tả sốt siêu vi cho fixture.")
    return ext, [alignment("m1", "NIL", None, candidates=[
        {"target_uri": DENGUE, "retrieval_score": 0.93, "semantic_relation": "RELATED", "method": "embedding"}])]


def test_provisional_concept_keeps_candidates_unconfirmed_and_never_links_to_mesh():
    pl = EvolutionPipeline()
    ext, aligns = _nil_doc()
    create = one(pl.enrich(ext, aligns), UpdateAction.CREATE_PROVISIONAL)
    pl.validate_all()
    pl.approve(create.proposal_id)  # D5: provisional concepts are always reviewed
    result = _applied(pl.apply_accepted(), create.proposal_id)
    assert result.outcome is ApplyOutcome.APPLIED

    lc_id = create.payload["proposed_local_concept_id"]  # Module 4 contract: reuse the deterministic ID
    assert result.update_event.target_ref_after == Ref(kind=RefKind.LOCAL_CONCEPT, id=lc_id)
    lc = _node(pl, NodeLabel.LOCAL_CONCEPT, lc_id)
    assert lc["status"] == "PROVISIONAL" and lc["origin"] == "MEDEVOLVE"
    lc_key = NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=lc_id)
    match = pl.graph.state.edge(EdgeKey(type=EdgeType.CANDIDATE_MATCH, source=lc_key,
                                        target=NodeKey(label=NodeLabel.MESH_RECORD, id=DENGUE)))
    assert match["status"] == "UNCONFIRMED" and match["semantic_relation"] == "RELATED" and match["score"] == 0.93

    snapshot = pl.refresh()
    [term] = snapshot.find_lexical_terms("sốt siêu vi", "vi")
    assert [r.id for r in term.denotes] == [lc_id]  # no exactMatch to Dengue despite the 0.93 score
    assert snapshot.concept_exists(Ref(kind=RefKind.LOCAL_CONCEPT, id=lc_id))


def test_dependent_description_is_blocked_until_the_concept_is_applied():
    """Paper §2: dependency order; deferral of the CREATE blocks only its dependents."""
    pl = EvolutionPipeline()
    ext, aligns = _nil_doc()
    first = pl.enrich(ext, aligns)
    create, desc = one(first, UpdateAction.CREATE_PROVISIONAL), one(first, UpdateAction.ENRICH_DESCRIPTION)
    assert desc.depends_on == [create.proposal_id]
    pl.validate_all()
    assert pl.status_of(desc.proposal_id) is S.READY_FOR_VALIDATION  # blocked, not rejected
    assert pl.validations.latest_for(desc.proposal_id) is None
    pl.approve(create.proposal_id)
    [applied] = pl.apply_accepted()
    assert applied.outcome is ApplyOutcome.APPLIED

    pl.refresh()  # the applied CREATE wakes its dependents (kg.update.applied)
    [event] = [e for e in pl.events("kg.update.applied") if e["proposal_id"] == create.proposal_id]
    [woken] = pl.validator().handle_update_applied(event)
    assert woken.proposal.proposal_id == desc.proposal_id and woken.result.kg_revision_validated == KG_REVISION + 1
    result = _applied(pl.apply_accepted(), desc.proposal_id)
    assert result.outcome is ApplyOutcome.APPLIED
    concept = GraphQueries(pl.graph, pl.update_events).concept(create.payload["proposed_local_concept_id"])
    assert [d["node"]["text"] for d in concept["descriptions"]] == ["Mô tả sốt siêu vi cho fixture."]


def test_dependent_of_a_rejected_create_is_rejected_by_v3():
    pl = EvolutionPipeline()
    ext, aligns = _nil_doc()
    first = pl.enrich(ext, aligns)
    create, desc = one(first, UpdateAction.CREATE_PROVISIONAL), one(first, UpdateAction.ENRICH_DESCRIPTION)
    pl.validate_all()
    [task] = [t for t in pl.reviews.for_proposal(create.proposal_id)]
    pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.REJECT, reason="not a concept", **CLINICIAN)
    [out] = pl.validate_all()
    assert out.proposal.proposal_id == desc.proposal_id and out.proposal.status is S.REJECTED
    assert "DEPENDENCY_REJECTED" in out.result.reasons


# ------------------------------------------------------------------ merge


def test_merge_local_keeps_a_redirect_and_moves_references_with_a_log():
    data = {
        **BASE_KG,
        "local_concepts": [
            {"local_concept_id": LC_A, "preferred_label": "sốt siêu vi", "language": "vi"},
            {"local_concept_id": LC_B, "preferred_label": "sốt vi rút", "language": "vi"},
        ],
        "lexical_terms": [{"term_id": "lt_b", "surface": "sốt vi rút", "lang": "vi", "denotes": [LC_B],
                           "evidence_ids": ["ev_old"]}],
        "claims": [{"claim_id": "claim_b", "subject": LC_B, "predicate": "HAS_SYMPTOM", "object": FEVER,
                    "polarity": "POSITIVE", "qualifiers": {}, "evidence_ids": ["ev_old"]}],
    }
    pl = EvolutionPipeline(data)
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    merge = one(pl.enrich(ext, [alignment("m1", "EXACT", LC_A, candidates=[
        {"target_uri": LC_A, "retrieval_score": 0.9, "semantic_relation": "EXACT", "method": "x"},
        {"target_uri": LC_B, "retrieval_score": 0.9, "semantic_relation": "SYNONYM", "method": "x"},
    ])]), UpdateAction.MERGE_LOCAL)
    pl.validate_all()
    pl.approve(merge.proposal_id)
    result = _applied(pl.apply_accepted(), merge.proposal_id)
    assert result.outcome is ApplyOutcome.APPLIED

    merged = _node(pl, NodeLabel.LOCAL_CONCEPT, LC_B)
    assert merged["record_status"] == "MERGED" and merged["merged_into"] == LC_A  # kept, not deleted
    a, b = (NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=x) for x in (LC_A, LC_B))
    assert pl.graph.state.edge(EdgeKey(type=EdgeType.SUPERSEDED_BY, source=b, target=a))
    term = NodeKey(label=NodeLabel.LEXICAL_TERM, id="lt_b")
    assert pl.graph.state.edge(EdgeKey(type=EdgeType.DENOTES, source=term, target=b))["record_status"] == "MERGED"
    assert pl.graph.state.edge(EdgeKey(type=EdgeType.DENOTES, source=term, target=a))["redirected_from"] == LC_B
    assert _node(pl, NodeLabel.MEDICAL_CLAIM, "claim_b")["subject_ref"]["id"] == LC_A

    snapshot = pl.refresh()
    assert not snapshot.concept_exists(Ref(kind=RefKind.LOCAL_CONCEPT, id=LC_B))
    assert snapshot.find_claims(Ref(kind=RefKind.LOCAL_CONCEPT, id=LC_A), "HAS_SYMPTOM", Ref(kind=RefKind.MESH_RECORD, id=FEVER))
    # Rollback restores the references exactly (§13.4).
    pl.writer().compensate(merge.proposal_id, reason="wrong merge", actor_id="ops")
    assert _node(pl, NodeLabel.LOCAL_CONCEPT, LC_B)["record_status"] == "ACTIVE"
    assert _node(pl, NodeLabel.MEDICAL_CLAIM, "claim_b")["subject_ref"]["id"] == LC_B
    assert pl.graph.state.edge(EdgeKey(type=EdgeType.DENOTES, source=term, target=b))["record_status"] == "ACTIVE"


# ------------------------------------------------------------------ evidence gathering


def _surface_doc(run_id: str, doc_version: str, mention_id: str, context: str):
    ext = ExtractionBuilder(run_id=run_id, doc_version=doc_version)
    ext.mention(mention_id, "sốt xuất huyết Dengue", context=context)
    return ext, [alignment(mention_id, "EXACT", DENGUE, run_id=f"align_{run_id}")]


def test_noop_duplicate_evidence_is_gathered_and_later_evidence_is_attached():
    pl = EvolutionPipeline()
    a, aa = _surface_doc("ext_a", "dv_a", "ma", "Bài A nói về sốt xuất huyết Dengue.")
    b, bb = _surface_doc("ext_b", "dv_b", "mb", "Bài B cũng nói về sốt xuất huyết Dengue.")
    lexical = one(pl.enrich(a, aa), UpdateAction.ENRICH_LEXICAL)
    noop = one(pl.enrich(b, bb), UpdateAction.NO_OP)
    assert noop.payload["duplicate_of_proposal_id"] == lexical.proposal_id
    pl.validate_all()
    assert pl.status_of(noop.proposal_id) is S.ACCEPTED
    event = _applied(pl.apply_accepted(), lexical.proposal_id).update_event
    assert event.merged_duplicate_proposal_ids == [noop.proposal_id]
    assert event.evidence_ids == ["ev_ma", "ev_mb"] and event.document_version_ids == ["dv_a", "dv_b"]
    term_ref = event.target_ref_after
    assert _node(pl, NodeLabel.LEXICAL_TERM, term_ref.id)["evidence_ids"] == ["ev_ma", "ev_mb"]
    chains = GraphQueries(pl.graph, pl.update_events).evidence_of(term_ref)
    assert [c["document_version"]["document_version_id"] for c in chains] == ["dv_a", "dv_b"]

    pl.refresh()
    c, cc = _surface_doc("ext_c", "dv_c", "mc", "Bài C về sốt xuất huyết Dengue.")
    attach = one(pl.enrich(c, cc), UpdateAction.ATTACH_EVIDENCE)
    assert attach.target_ref == term_ref
    pl.validate_all()
    out = _applied(pl.apply_accepted(), attach.proposal_id)
    assert out.outcome is ApplyOutcome.APPLIED and out.update_event.target_ref_after == term_ref
    assert _node(pl, NodeLabel.LEXICAL_TERM, term_ref.id)["evidence_ids"] == ["ev_ma", "ev_mb", "ev_mc"]


# ------------------------------------------------------------------ rollback (§13.4)


def _applied_description(pl):
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    desc = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_DESCRIPTION)
    pl.validate_all()
    return desc, _applied(pl.apply_accepted(), desc.proposal_id).update_event


def test_rollback_is_a_compensating_event_and_history_stays_readable():
    """§18.1 audit + E2E-05: before/after are kept; the old revision can still be inspected."""
    pl = EvolutionPipeline()
    desc, applied = _applied_description(pl)
    desc_ref = applied.target_ref_after
    target = Ref(kind=RefKind.MESH_RECORD, id=DENGUE)

    with pytest.raises(ValueError):
        pl.writer().compensate(desc.proposal_id, reason=" ", actor_id="ops")
    comp = pl.writer().compensate(desc.proposal_id, reason="Expert: wrong description", actor_id="ops")
    assert comp.kind is UpdateKind.COMPENSATION and comp.compensates_update_event_id == applied.update_event_id
    assert comp.graph_revision_before == applied.graph_revision_after
    assert pl.writer().compensate(desc.proposal_id, reason="again", actor_id="ops") == comp  # idempotent
    assert pl.status_of(desc.proposal_id) is S.APPLIED  # history: the apply happened

    node = _node(pl, NodeLabel.DESCRIPTION, desc_ref.id)
    assert node["record_status"] == "ROLLED_BACK" and node["text"]  # retired, not deleted
    assert not pl.refresh().find_descriptions(target, "vi")
    assert pl.graph.snapshot(applied.graph_revision_after).find_descriptions(target, "vi")
    assert not pl.graph.snapshot(applied.graph_revision_before).find_descriptions(target, "vi")
    # Evidence is never deleted by a rollback.
    assert _node(pl, NodeLabel.EVIDENCE, desc.evidence_ids[0]) is not None
    kinds = [e.kind for e in GraphQueries(pl.graph, pl.update_events).update_events(proposal_id=desc.proposal_id)]
    assert kinds == [UpdateKind.APPLY, UpdateKind.COMPENSATION]


def test_rolling_back_a_concept_flags_dependent_records_for_revalidation():
    pl = EvolutionPipeline()
    ext, aligns = _nil_doc()
    create = one(pl.enrich(ext, aligns), UpdateAction.CREATE_PROVISIONAL)
    pl.validate_all()
    pl.approve(create.proposal_id)
    pl.apply_accepted()
    pl.refresh()
    desc = one(pl.enrich(ext, aligns), UpdateAction.ENRICH_DESCRIPTION)
    pl.validate_all()
    desc_ref = _applied(pl.apply_accepted(), desc.proposal_id).update_event.target_ref_after

    pl.writer().compensate(create.proposal_id, reason="Not a real concept", actor_id="ops")
    assert _node(pl, NodeLabel.LOCAL_CONCEPT, create.payload["proposed_local_concept_id"])["record_status"] == "ROLLED_BACK"
    flagged = _node(pl, NodeLabel.DESCRIPTION, desc_ref.id)
    assert flagged["record_status"] == "NEEDS_REVALIDATION"  # not auto-merged elsewhere (§13.4)


def test_post_accept_audit_rejection_of_an_applied_proposal_is_compensated():
    pl = EvolutionPipeline(validation_config=auto_accept_config(audit_sample_rate=1.0))
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    lexical = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    out = pl.validator().validate(lexical.proposal_id)
    pl.apply_accepted()
    task = pl.reviewer().decide(out.audit_task.review_task_id, decision=ReviewDecision.REJECT,
                                reason="Sai thuật ngữ.", **CLINICIAN)
    assert task.requires_compensation
    report = pl.writer().reconcile()
    assert report.compensated == [lexical.proposal_id]
    assert pl.writer().reconcile().compensated == []
    [comp] = [e for e in pl.update_events.all() if e.kind is UpdateKind.COMPENSATION]
    assert comp.review_task_id == task.review_task_id and "Sai thuật ngữ" in comp.reason


def test_cannot_compensate_something_never_applied():
    pl = EvolutionPipeline()
    with pytest.raises(ContractViolation):
        pl.writer().compensate("nope", reason="x", actor_id="ops")


# ------------------------------------------------------------------ source corrections (§14.4)


def _removed_event(event_id="evt_removed"):
    return {"event_type": "document.source_removed", "event_id": event_id, "document_version_id": "dv_001"}


def test_retracted_source_marks_applied_records_without_deleting_evidence():
    """§18.1 retraction / §14.4 step 5: RETRACTED_BY_SOURCE, audit and evidence kept."""
    pl = EvolutionPipeline()
    desc, applied = _applied_description(pl)
    pl.upstream.set_version_status("dv_001", "SOURCE_REMOVED")
    pl.validator(kg=pl.refresh()).on_document_event(_removed_event())
    requests = pl.events("kg.revalidation.requested")
    assert desc.proposal_id in {r["proposal_id"] for r in requests}

    writer = pl.writer()
    marks = [writer.handle_revalidation_requested(r) for r in requests]
    [mark] = [m for m in marks if m.proposal_id == desc.proposal_id]
    assert mark.update_event.kind is UpdateKind.STATUS_CHANGE and mark.update_event.action == "RETRACT"
    node = _node(pl, NodeLabel.DESCRIPTION, applied.target_ref_after.id)
    assert node["record_status"] == "RETRACTED_BY_SOURCE"
    evidence = _node(pl, NodeLabel.EVIDENCE, desc.evidence_ids[0])
    assert evidence is not None and evidence["validity_status"] == "RETRACTED_BY_SOURCE"
    assert _node(pl, NodeLabel.DOCUMENT_VERSION, "dv_001")["validity_status"] == "RETRACTED_BY_SOURCE"
    assert not pl.refresh().find_descriptions(Ref(kind=RefKind.MESH_RECORD, id=DENGUE), "vi")
    # E2E-05: the graph before the correction is still inspectable.
    assert pl.graph.snapshot(applied.graph_revision_after).find_descriptions(Ref(kind=RefKind.MESH_RECORD, id=DENGUE), "vi")
    # Redelivery does nothing.
    again = writer.handle_revalidation_requested(requests[0])
    assert again.codes == ["DUPLICATE_DELIVERY"]


def test_superseded_version_flags_records_but_keeps_them_visible():
    pl = EvolutionPipeline()
    desc, applied = _applied_description(pl)
    pl.upstream.set_version_status("dv_001", "SUPERSEDED", superseded_by="dv_002")
    pl.validator(kg=pl.refresh()).on_document_event({
        "event_type": "document.version.superseded", "event_id": "evt_sup", "previous_document_version_id": "dv_001",
        "document_version_id": "dv_002"})
    for request in pl.events("kg.revalidation.requested"):
        pl.writer().handle_revalidation_requested(request)
    node = _node(pl, NodeLabel.DESCRIPTION, applied.target_ref_after.id)
    assert node["record_status"] == "NEEDS_REVALIDATION" and node["revalidation_reason"] == "SUPERSEDED"
    # Still visible so nobody proposes it again while it is being re-checked.
    assert pl.refresh().find_descriptions(Ref(kind=RefKind.MESH_RECORD, id=DENGUE), "vi")
