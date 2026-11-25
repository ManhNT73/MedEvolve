"""Optimistic concurrency (§13.3), crash recovery / reconciliation (§13.2) and invariant guards (§9.2, §16.5)."""

import pytest
from builders import DENGUE, FEVER, KG_REVISION, EvolutionPipeline, ExtractionBuilder, alignment, one, tamper

from medevolve.domain.enums import ProposalStatus, UpdateAction
from medevolve.domain.evolution import ApplyOutcome, EdgeKey, EdgeType, NodeKey, NodeLabel, PatchOp, UpdateKind
from medevolve.evolution import EvolutionPolicyConfig, PatchBuilder, PatchConflict, StaleRevisionPolicy
from medevolve.persistence.graph_memory import GraphWriteError, OfficialGraphWriteRefused, StaleGraphRevision

S = ProposalStatus
STRICT = EvolutionPolicyConfig(stale_revision_policy=StaleRevisionPolicy.STRICT)


def _two_terms(pl: EvolutionPipeline):
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    result = pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)])
    pl.validate_all()
    first, second = sorted(
        (p for p in result.proposals if p.action is UpdateAction.ENRICH_LEXICAL), key=lambda p: p.subject_ref.id
    )
    return first, second


# ------------------------------------------------------------------ §13.3


def test_strict_policy_refuses_stale_revision_then_revalidation_allows_apply():
    """§18.1 revision control: stale revision -> 409 + revalidate, never a blind apply."""
    pl = EvolutionPipeline(evolution_config=STRICT)
    first, second = _two_terms(pl)
    assert pl.apply(first.proposal_id).outcome is ApplyOutcome.APPLIED

    conflict = pl.apply(second.proposal_id)
    assert conflict.outcome is ApplyOutcome.CONFLICT and conflict.http_status == 409
    assert conflict.codes == ["STALE_KG_REVISION"] and pl.status_of(second.proposal_id) is S.ACCEPTED
    [event] = pl.events("kg.apply.conflict")
    assert (event["expected_kg_revision"], event["current_kg_revision"]) == (KG_REVISION, KG_REVISION + 1)

    # Module 5 revalidates on the current snapshot -> new run, new proposal.accepted at r46.
    out = pl.validator(kg=pl.refresh()).validate(second.proposal_id, reason="apply.409")
    assert out.result.kg_revision_validated == KG_REVISION + 1 and out.proposal.status is S.ACCEPTED
    results = {r.proposal_id: r for r in pl.apply_accepted()}
    assert results[second.proposal_id].outcome is ApplyOutcome.APPLIED
    assert results[second.proposal_id].update_event.rebased_from_revision is None
    assert pl.graph.revision == KG_REVISION + 2


def test_disjoint_intermediate_commits_are_proven_safe_and_recorded():
    pl = EvolutionPipeline()  # REBASE_IF_DISJOINT (configs/evolution_policy.yaml)
    first, second = _two_terms(pl)
    pl.apply(first.proposal_id)
    out = pl.apply(second.proposal_id)
    assert out.outcome is ApplyOutcome.APPLIED
    assert out.update_event.rebased_from_revision == KG_REVISION
    assert out.update_event.graph_revision_before == KG_REVISION + 1
    assert pl.events("kg.apply.conflict") == []


def test_overlapping_intermediate_commit_is_a_conflict_even_when_rebasing():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả thứ nhất cho fixture.")
    ext.description("d2", "m1", "Mô tả thứ hai cho fixture.")
    result = pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)])
    pl.validate_all()
    d1, d2 = sorted((p for p in result.proposals if p.action is UpdateAction.ENRICH_DESCRIPTION),
                    key=lambda p: p.subject_ref.id)
    assert pl.apply(d1.proposal_id).outcome is ApplyOutcome.APPLIED

    out = pl.apply(d2.proposal_id)
    # The validation of d2 looked for duplicate descriptions of Dengue/vi; d1 changed that answer.
    assert out.outcome is ApplyOutcome.CONFLICT
    assert out.detail["overlapping_keys"] == [f"desc:MESH_RECORD:{DENGUE}|vi"]
    pl.validator(kg=pl.refresh()).validate(d2.proposal_id, reason="apply.409")
    assert {r.proposal_id: r.outcome for r in pl.apply_accepted()}[d2.proposal_id] is ApplyOutcome.APPLIED


def test_patch_preconditions_catch_a_duplicate_that_appeared_in_the_graph():
    pl = EvolutionPipeline()
    first, _ = _two_terms(pl)
    builder = PatchBuilder(pl.graph.state, pl.upstream)
    built = builder.build(first, update_event_id="ev-1", validation_run_id="run-1")
    pl.graph.commit("ev-1", built.ops, kind=UpdateKind.APPLY, expected_revision=pl.graph.revision, proposal_id="other")
    with pytest.raises(PatchConflict) as exc:
        PatchBuilder(pl.graph.state, pl.upstream).build(first, update_event_id="ev-2", validation_run_id="run-1")
    assert exc.value.codes == ["DUPLICATE_IN_GRAPH"]


# ------------------------------------------------------------------ §13.2


def test_crash_between_graph_commit_and_event_log_is_finished_by_reconciliation(monkeypatch):
    pl = EvolutionPipeline()
    first, second = _two_terms(pl)
    original = pl.update_events.save

    def crash(event):
        raise RuntimeError("PostgreSQL went away")

    monkeypatch.setattr(pl.update_events, "save", crash)
    with pytest.raises(RuntimeError):
        pl.apply(first.proposal_id)
    assert pl.graph.revision == KG_REVISION + 1 and pl.status_of(first.proposal_id) is S.APPLYING
    assert len(pl.update_events) == 0

    monkeypatch.setattr(pl.update_events, "save", original)
    report = pl.writer().reconcile()
    assert first.proposal_id in report.finished and second.proposal_id in report.applied
    assert pl.status_of(first.proposal_id) is S.APPLIED
    assert pl.update_events.apply_event_for(first.proposal_id).graph_revision_after == KG_REVISION + 1
    assert pl.graph.revision == KG_REVISION + 2  # nothing committed twice
    # Redelivered event after recovery: the stored result, no new write.
    [event] = pl.accepted_events(first.proposal_id)
    assert pl.writer().handle_proposal_accepted(event).outcome is ApplyOutcome.ALREADY_APPLIED
    assert len(pl.events("kg.update.applied")) == 2


def test_graph_write_failures_are_retried_then_sent_to_manual_recovery(monkeypatch):
    pl = EvolutionPipeline(evolution_config=EvolutionPolicyConfig(max_apply_attempts=2))
    first, second = _two_terms(pl)
    real_commit = pl.graph.commit
    calls = {"n": 0}

    def flaky(*args, **kw):
        calls["n"] += 1
        raise GraphWriteError("neo4j unavailable")

    monkeypatch.setattr(pl.graph, "commit", flaky)
    [event] = pl.accepted_events(first.proposal_id)
    out = pl.writer().handle_proposal_accepted(event)
    assert out.outcome is ApplyOutcome.FAILED and pl.status_of(first.proposal_id) is S.APPLY_FAILED
    assert not pl.processed.is_processed("evolution.proposal_accepted", event["event_id"])  # not ACKed
    out = pl.writer().handle_proposal_accepted(event)
    assert "APPLY_ATTEMPTS_EXHAUSTED" in out.codes and pl.status_of(first.proposal_id) is S.MANUAL_RECOVERY

    # The other proposal fails once, then the reconciliation retry succeeds.
    pl.writer().handle_proposal_accepted(pl.accepted_events(second.proposal_id)[0])
    assert pl.status_of(second.proposal_id) is S.APPLY_FAILED
    monkeypatch.setattr(pl.graph, "commit", real_commit)
    report = pl.writer().reconcile()
    assert report.applied == [second.proposal_id]
    assert pl.status_of(second.proposal_id) is S.APPLIED
    statuses = [e.to_status for e in pl.audit.for_proposal(second.proposal_id)]
    assert statuses[-4:] == [S.APPLYING, S.APPLY_FAILED, S.APPLYING, S.APPLIED]


def test_reconciliation_applies_accepted_proposals_whose_event_was_lost():
    pl = EvolutionPipeline()
    first, second = _two_terms(pl)
    report = pl.writer().reconcile()
    assert sorted(report.applied) == sorted([first.proposal_id, second.proposal_id])
    assert pl.writer().reconcile().applied == []


# ------------------------------------------------------------------ invariants


def test_tampered_accepted_proposal_touching_official_mesh_goes_to_manual_recovery():
    """§18.1 MeSH immutability: the guard runs again at apply time on the stored row (§16.5)."""
    pl = EvolutionPipeline()
    first, _ = _two_terms(pl)
    tamper(pl, pl.ledger.get(first.proposal_id), payload={"official_scope_note": "rewritten"})
    out = pl.apply(first.proposal_id)
    assert out.outcome is ApplyOutcome.UNPROCESSABLE and out.codes == ["OFFICIAL_MESH_MUTATION"]
    assert pl.status_of(first.proposal_id) is S.MANUAL_RECOVERY and pl.graph.revision == KG_REVISION


def test_candidate_match_is_never_written_as_an_exact_denotation():
    """§18.1 entity linking / §9.2 rule 4: RELATED with a high score never becomes DENOTES."""
    pl = EvolutionPipeline()
    first, _ = _two_terms(pl)
    tamper(pl, pl.ledger.get(first.proposal_id), payload={"mapping_type": "RELATED"})
    out = pl.apply(first.proposal_id)
    assert out.codes == ["CANDIDATE_MATCH_UPGRADED_TO_EXACT"] and pl.graph.revision == KG_REVISION


def test_graph_store_refuses_official_writes_stale_commits_and_replays_by_event_id():
    pl = EvolutionPipeline()
    mesh = NodeKey(label=NodeLabel.MESH_RECORD, id=DENGUE)
    with pytest.raises(OfficialGraphWriteRefused):
        pl.graph.commit("e1", [PatchOp(op="SET_NODE_PROPS", node=mesh, props={"official_scope_note": "x"})],
                        kind=UpdateKind.APPLY, expected_revision=KG_REVISION)
    with pytest.raises(StaleGraphRevision):
        pl.graph.commit("e2", [], kind=UpdateKind.APPLY, expected_revision=KG_REVISION - 1)
    lc = NodeKey(label=NodeLabel.LOCAL_CONCEPT, id="MEDE:LC:00000000-0000-0000-0000-000000000001")
    op = PatchOp(op="CREATE_NODE", node=lc, props={"preferred_label": "x", "label_norm": "x", "language": "vi"})
    c1, created = pl.graph.commit("e3", [op], kind=UpdateKind.APPLY, expected_revision=KG_REVISION)
    c2, again = pl.graph.commit("e3", [op], kind=UpdateKind.APPLY, expected_revision=KG_REVISION + 1)
    assert created and not again and c1 == c2 and pl.graph.revision == KG_REVISION + 1
    with pytest.raises(OfficialGraphWriteRefused):
        pl.graph.commit("e4", [PatchOp(op="UPSERT_EDGE", edge=EdgeKey(type=EdgeType.HAS_TERM, source=mesh, target=lc))],
                        kind=UpdateKind.APPLY, expected_revision=KG_REVISION + 1)


def test_config_cannot_disable_read_only_mesh_or_revision_check():
    with pytest.raises(ValueError):
        EvolutionPolicyConfig(official_mesh_read_only=False)
    with pytest.raises(ValueError):
        EvolutionPolicyConfig(require_revision_check=False)


def test_claim_endpoints_must_still_exist():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2")
    claim = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)]),
                UpdateAction.ENRICH_CLAIM)
    nodes = pl.graph.state.nodes
    nodes[("MeSHRecord", FEVER)] = {**nodes[("MeSHRecord", FEVER)], "record_status": "OBSOLETE"}
    with pytest.raises(PatchConflict) as exc:
        PatchBuilder(pl.graph.state, pl.upstream).build(claim, update_event_id="e", validation_run_id="r")
    assert exc.value.codes == ["CLAIM_OBJECT_NOT_IN_GRAPH"]
