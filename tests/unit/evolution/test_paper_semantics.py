"""Paper §2 semantics in modules 4–6: typed relations for broader/narrower/related matches, MERGE
redirects for retired identifiers, the statement view (Δ+/Δ-) and the graph invariants."""

from builders import BASE_KG, CLINICIAN, DENGUE, FEVER, EvolutionPipeline, ExtractionBuilder, alignment, one, tamper

from medevolve.domain.enums import Language, ProposalStatus, ReviewDecision, UpdateAction
from medevolve.domain.evolution import EdgeKey, EdgeType, NodeKey, NodeLabel
from medevolve.domain.hashing import local_concept_id_from_key
from medevolve.domain.refs import Ref
from medevolve.enrichment.deduplicator import provisional_dedup_key
from medevolve.evolution.invariants import (
    check_anchor_validity,
    check_graph_invariants,
    check_layer_disjoint,
    check_redirect_consistency,
)
from medevolve.evolution.statements import local_statements, official_statements, statement_delta

S = ProposalStatus
SOT_CAO = local_concept_id_from_key(provisional_dedup_key("sốt cao", Language.VI, "SYMPTOM_OR_SIGN"))
LC_A = "MEDE:LC:11111111-1111-4111-8111-111111111111"
LC_B = "MEDE:LC:22222222-2222-4222-8222-222222222222"


def _narrower_doc(run_id="ext_1", doc_version="dv_1", mention_id="m1"):
    ext = ExtractionBuilder(run_id=run_id, doc_version=doc_version, chunk=f"ch_{run_id}")
    ext.mention(mention_id, "sốt cao", "SYMPTOM_OR_SIGN")
    return ext, [alignment(mention_id, "NARROWER", FEVER, run_id=f"a_{run_id}")]


def _lc(i: str) -> NodeKey:
    return NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=i)


# ------------------------------------------------------------------ typed relations


def test_narrower_match_becomes_a_typed_relation_between_distinct_concepts_never_identity():
    pl = EvolutionPipeline()
    ext, aligns = _narrower_doc()
    first = pl.enrich(ext, aligns)
    create, relation = one(first, UpdateAction.CREATE_PROVISIONAL), one(first, UpdateAction.LINK_RELATION)
    assert relation.depends_on == [create.proposal_id] and relation.change_type.value == "LINK"
    pl.validate_all()
    assert pl.status_of(relation.proposal_id) is S.READY_FOR_VALIDATION  # blocked on the CREATE
    pl.approve(create.proposal_id)
    pl.apply_accepted()
    pl.refresh()
    [event] = [e for e in pl.events("kg.update.applied") if e["proposal_id"] == create.proposal_id]
    [woken] = pl.validator().handle_update_applied(event)
    assert woken.proposal.status is S.ACCEPTED
    pl.apply_accepted()

    edge = pl.graph.state.edge(EdgeKey(type=EdgeType.CONCEPT_RELATION, source=_lc(SOT_CAO),
                                       target=NodeKey(label=NodeLabel.MESH_RECORD, id=FEVER)))
    assert edge["relation"] == "NARROWER" and edge["origin"] == "MEDEVOLVE" and edge["evidence_ids"]
    snapshot = pl.refresh()
    [rel] = snapshot.find_concept_relations(Ref(kind="LOCAL_CONCEPT", id=SOT_CAO))
    assert rel.relation == "NARROWER" and rel.target_ref.id == FEVER
    [term] = snapshot.find_lexical_terms("sốt cao", "vi")
    assert [r.id for r in term.denotes] == [SOT_CAO]  # identity only with its own concept
    # Replaying Module 4 changes nothing.
    assert not pl.enrich(ext, aligns).new_proposals


def test_relation_stronger_than_the_alignment_is_rejected():
    data = {**BASE_KG, "local_concepts": [{"local_concept_id": SOT_CAO, "preferred_label": "sốt cao", "language": "vi"}]}
    pl = EvolutionPipeline(data)
    ext, aligns = _narrower_doc()
    relation = one(pl.enrich(ext, aligns), UpdateAction.LINK_RELATION)
    assert relation.depends_on == []  # the concept already exists
    tamper(pl, relation, payload={"relation": "BROADER"})
    [out] = [o for o in pl.validate_all() if o.proposal.proposal_id == relation.proposal_id]
    assert out.proposal.status is S.REJECTED and "MAPPING_NOT_SUPPORTED_BY_ALIGNMENT" in out.result.reasons


# ------------------------------------------------------------------ merge redirects


def _merge_setup():
    data = {
        **BASE_KG,
        "local_concepts": [
            {"local_concept_id": LC_A, "preferred_label": "sốt siêu vi", "language": "vi"},
            {"local_concept_id": LC_B, "preferred_label": "sốt vi rút", "language": "vi"},
        ],
        "concept_relations": [{"source": LC_B, "relation": "RELATED", "target": DENGUE, "evidence_ids": ["ev_old"]}],
    }
    pl = EvolutionPipeline(data)
    ext = ExtractionBuilder(run_id="ext_m", doc_version="dv_m", chunk="ch_m")
    ext.mention("m1", "sốt siêu vi")
    merge = one(pl.enrich(ext, [alignment("m1", "EXACT", LC_A, run_id="a_m", candidates=[
        {"target_uri": LC_A, "retrieval_score": 0.9, "semantic_relation": "EXACT", "method": "x"},
        {"target_uri": LC_B, "retrieval_score": 0.9, "semantic_relation": "SYNONYM", "method": "x"},
    ])]), UpdateAction.MERGE_LOCAL)
    return pl, merge


def test_merge_moves_typed_relations_and_retired_ids_resolve_to_the_survivor():
    pl, merge = _merge_setup()
    # A description of LC_B is accepted before the merge is applied...
    ext = ExtractionBuilder(run_id="ext_d", doc_version="dv_d", chunk="ch_d")
    ext.mention("m2", "sốt vi rút")
    ext.description("d2", "m2", "Mô tả sốt vi rút cho fixture.")
    desc = one(pl.enrich(ext, [alignment("m2", "EXACT", LC_B, run_id="a_d")]), UpdateAction.ENRICH_DESCRIPTION)
    pl.validate_all()
    assert pl.status_of(desc.proposal_id) is S.ACCEPTED
    pl.approve(merge.proposal_id)
    merged = pl.apply(merge.proposal_id)
    assert merged.outcome.value == "APPLIED"

    state = pl.graph.state
    dengue = NodeKey(label=NodeLabel.MESH_RECORD, id=DENGUE)
    assert state.edge(EdgeKey(type=EdgeType.CONCEPT_RELATION, source=_lc(LC_B), target=dengue))["record_status"] == "MERGED"
    assert state.edge(EdgeKey(type=EdgeType.CONCEPT_RELATION, source=_lc(LC_A), target=dengue))["redirected_from"] == LC_B
    snapshot = pl.refresh()
    assert snapshot.resolve_concept(Ref(kind="LOCAL_CONCEPT", id=LC_B)) == Ref(kind="LOCAL_CONCEPT", id=LC_A)

    # ...then revalidated on the new graph: LC_B is retired and resolves through the redirect.
    out = pl.validator().validate(desc.proposal_id, reason="apply.409")
    v3 = next(g for g in out.result.gates if g.gate.value == "V3_ONTOLOGY")
    assert out.proposal.status is S.ACCEPTED and "CONCEPT_RESOLVED_THROUGH_MERGE" in v3.codes
    applied = pl.apply(desc.proposal_id)
    assert applied.outcome.value == "APPLIED"
    node = pl.graph.state.node(NodeKey(label=NodeLabel.DESCRIPTION, id=applied.update_event.target_ref_after.id))
    assert node["target_ref"]["id"] == LC_A
    assert "resolved through merge" in applied.update_event.reason
    assert check_redirect_consistency(pl.graph.state) == []


# ------------------------------------------------------------------ statements and invariants


def test_statement_view_layers_are_disjoint_and_a_merge_has_a_non_empty_delta_minus():
    pl, merge = _merge_setup()
    official_before = official_statements(pl.graph.state)
    before = local_statements(pl.graph.state)
    assert official_before and all(s.layer == "M" for s in official_before)
    assert not {(s.subject, s.predicate, s.object) for s in before} & {(s.subject, s.predicate, s.object) for s in official_before}
    pl.validate_all()
    pl.approve(merge.proposal_id)
    pl.apply(merge.proposal_id)
    delta = statement_delta(before, local_statements(pl.graph.state))
    assert delta.disjoint and delta.local_only
    removed = {(s.subject, s.predicate) for s in delta.removed}
    assert (f"LocalConcept:{LC_B}", "rdf:type") in removed  # retired, still in history
    assert any(s.predicate == "SUPERSEDED_BY" for s in delta.added)
    assert official_statements(pl.graph.state) == official_before  # MeSH never touched
    assert check_graph_invariants(pl.graph.state, mesh_baseline=official_before, upstream=pl.upstream) == []


def test_invariant_checks_detect_broken_anchors_layers_and_redirects():
    pl = EvolutionPipeline()
    ext, aligns = _narrower_doc()
    create = one(pl.enrich(ext, aligns), UpdateAction.CREATE_PROVISIONAL)
    pl.validate_all()
    pl.approve(create.proposal_id)
    pl.apply_accepted()
    state = pl.graph.state
    assert check_anchor_validity(state, pl.upstream) == []
    # Corrupt one anchor, one origin and one redirect.
    ev = next(k for k in state.nodes if k[0] == "Evidence")
    state.nodes[ev]["end_char"] = 10_000
    state.nodes[("LocalConcept", SOT_CAO)]["origin"] = "NLM"
    state.nodes[("LocalConcept", SOT_CAO)].update(record_status="MERGED", merged_into="MEDE:LC:missing")
    assert {v.code for v in check_anchor_validity(state, pl.upstream)} == {"ANCHOR_INVALID"}
    assert {v.code for v in check_layer_disjoint(state)} == {"LAYER_OVERLAP"}
    assert {v.code for v in check_redirect_consistency(state)} == {"REDIRECT_INCONSISTENT"}


def test_reviewer_rejection_of_merge_keeps_both_concepts():
    pl, merge = _merge_setup()
    pl.validate_all()
    [task] = pl.reviews.for_proposal(merge.proposal_id)
    pl.reviewer().decide(task.review_task_id, decision=ReviewDecision.REJECT, reason="different concepts", **CLINICIAN)
    assert pl.status_of(merge.proposal_id) is S.REJECTED_BY_HUMAN
    snapshot = pl.refresh()
    assert snapshot.concept_exists(Ref(kind="LOCAL_CONCEPT", id=LC_B))
