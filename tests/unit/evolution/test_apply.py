"""Module 6 apply path: provenance, idempotency, permissions and the state/validation gates (§9, §12.3, §16.5, §18.1)."""

from builders import DENGUE, FEVER, KG_REVISION, EvolutionPipeline, ExtractionBuilder, alignment, kg_snapshot, one

from medevolve.domain.enums import ActorRole, ProposalStatus, RefKind, UpdateAction
from medevolve.domain.evolution import ApplyOutcome, EdgeKey, EdgeType, NodeKey, NodeLabel, UpdateKind
from medevolve.domain.refs import Ref
from medevolve.evolution import GraphQueries

S = ProposalStatus


def _doc(pl: EvolutionPipeline, *, predicate: str = "HAS_SYMPTOM"):
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    ext.claim("c1", "m1", predicate, "m2")
    return pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)])


def _lexical(result):
    return next(p for p in result.proposals if p.action is UpdateAction.ENRICH_LEXICAL and p.subject_ref.id == "m1")


def test_applied_lexical_term_carries_origin_evidence_and_provenance_chain():
    pl = EvolutionPipeline()
    lexical = _lexical(_doc(pl))
    pl.validate_all()

    out = pl.apply(lexical.proposal_id)
    assert out.outcome is ApplyOutcome.APPLIED and out.http_status == 200
    assert pl.status_of(lexical.proposal_id) is S.APPLIED
    event = out.update_event
    assert (event.graph_revision_before, event.graph_revision_after) == (KG_REVISION, KG_REVISION + 1)
    assert event.kind is UpdateKind.APPLY and event.idempotency_key == lexical.idempotency_key
    assert event.validated_by == "validation-service" and event.evidence_ids == lexical.evidence_ids
    assert event.source_ids == ["src_test"] and event.document_version_ids == ["dv_001"]
    assert event.inverse_patch  # every update can be undone (§9.2 rule 6)

    term_ref = event.target_ref_after
    assert term_ref.kind is RefKind.LEXICAL_TERM
    term = pl.graph.state.node(NodeKey(label=NodeLabel.LEXICAL_TERM, id=term_ref.id))
    assert term["origin"] == "MEDEVOLVE" and term["proposal_id"] == lexical.proposal_id
    denotes = pl.graph.state.edge(EdgeKey(type=EdgeType.DENOTES, source=NodeKey(label=NodeLabel.LEXICAL_TERM, id=term_ref.id),
                                          target=NodeKey(label=NodeLabel.MESH_RECORD, id=DENGUE)))
    assert denotes["mapping_type"] == "EXACT" and denotes["origin"] == "MEDEVOLVE"

    [chain] = GraphQueries(pl.graph, pl.update_events).evidence_of(term_ref)
    assert chain["evidence"]["document_version_id"] == "dv_001" and chain["source"]["source_id"] == "src_test"
    assert chain["evidence"]["offset_unit"] == "unicode_code_point"

    # The new term is visible to the next batch (modules 3–5 read the projection).
    snapshot = pl.refresh()
    assert snapshot.revision == KG_REVISION + 1
    assert any(DENGUE == t.denotes[0].id for t in snapshot.find_lexical_terms("sốt xuất huyết dengue", "vi"))

    [applied] = pl.events("kg.update.applied")
    assert applied["proposal_id"] == lexical.proposal_id and applied["graph_revision_after"] == KG_REVISION + 1


def test_e2e01_description_attaches_to_mesh_record_and_official_data_is_unchanged():
    pl = EvolutionPipeline()
    desc = one(_doc(pl), UpdateAction.ENRICH_DESCRIPTION)
    pl.validate_all()
    before = {k: dict(v) for k, v in pl.graph.state.nodes.items() if k[0] in ("MeSHRecord", "MeSHTerm")}

    out = pl.apply(desc.proposal_id)
    assert out.outcome is ApplyOutcome.APPLIED
    after = {k: dict(v) for k, v in pl.graph.state.nodes.items() if k[0] in ("MeSHRecord", "MeSHTerm")}
    assert before == after  # official_scope_note & co. untouched (§14.1 step 8)
    concept = GraphQueries(pl.graph, pl.update_events).concept(DENGUE)
    [d] = concept["descriptions"]
    assert d["node"]["language"] == "vi" and d["node"]["origin"] == "MEDEVOLVE"
    assert pl.refresh().find_descriptions(Ref(kind=RefKind.MESH_RECORD, id=DENGUE), "vi")


def test_same_proposal_redelivered_or_replayed_yields_one_update_event():
    """§18.1 proposal idempotency + §13.2: at-least-once delivery never duplicates a change."""
    pl = EvolutionPipeline()
    lexical = _lexical(_doc(pl))
    pl.validate_all()
    [event] = pl.accepted_events(lexical.proposal_id)

    first = pl.writer().handle_proposal_accepted(event)
    assert first.outcome is ApplyOutcome.APPLIED
    assert pl.writer().handle_proposal_accepted(event) is None  # consumer dedup
    again = pl.apply(lexical.proposal_id)  # direct replay with the same idempotency key
    assert again.outcome is ApplyOutcome.ALREADY_APPLIED and again.http_status == 200
    assert again.update_event == first.update_event
    assert len(pl.update_events) == 1 and pl.graph.revision == KG_REVISION + 1
    assert len(pl.events("kg.update.applied")) == 1


def test_apply_requires_kg_writer_role_and_the_proposal_idempotency_key():
    pl = EvolutionPipeline()
    lexical = _lexical(_doc(pl))
    pl.validate_all()

    forbidden = pl.apply(lexical.proposal_id, role=ActorRole.AGENT_WORKER)
    assert forbidden.outcome is ApplyOutcome.FORBIDDEN and forbidden.http_status == 403
    wrong_key = pl.apply(lexical.proposal_id, idempotency_key="0" * 64)
    assert wrong_key.outcome is ApplyOutcome.UNPROCESSABLE and wrong_key.codes == ["IDEMPOTENCY_KEY_MISMATCH"]
    assert pl.graph.revision == KG_REVISION and pl.status_of(lexical.proposal_id) is S.ACCEPTED


def test_claim_waiting_for_review_is_not_applied_until_a_human_approves():
    """§18.1 risk policy / E2E-03: an unreviewed treatment claim never reaches the graph."""
    pl = EvolutionPipeline()
    claim = one(_doc(pl, predicate="TREATMENT_CONTEXT"), UpdateAction.ENRICH_CLAIM)
    pl.validate_all()
    assert pl.status_of(claim.proposal_id) is S.PENDING_REVIEW

    blocked = pl.apply(claim.proposal_id)
    assert blocked.outcome is ApplyOutcome.UNPROCESSABLE and blocked.codes == ["INVALID_PROPOSAL_STATE"]
    assert pl.graph.revision == KG_REVISION

    pl.approve(claim.proposal_id, reason="Evidence states it.")
    [result] = [r for r in pl.apply_accepted() if r.proposal_id == claim.proposal_id]
    assert result.outcome is ApplyOutcome.APPLIED
    event = result.update_event
    assert event.review_task_id is not None and event.validated_by == "dr_a"
    claim_key = NodeKey(label=NodeLabel.MEDICAL_CLAIM, id=event.target_ref_after.id)
    node = pl.graph.state.node(claim_key)
    assert node["validation_status"] == "APPROVED_BY_HUMAN" and node["epistemic_status"] == "SOURCE_REPORTED"
    assert node["predicate"] == "TREATMENT_CONTEXT" and node["polarity"] == "POSITIVE"
    edges = {e.type for e, _ in pl.graph.state.iter_edges(source=claim_key)}
    assert {EdgeType.ABOUT_SUBJECT, EdgeType.ABOUT_OBJECT, EdgeType.SUPPORTED_BY} <= edges
    [claim_view] = pl.refresh().find_claims(Ref(kind=RefKind.MESH_RECORD, id=DENGUE), "TREATMENT_CONTEXT",
                                            Ref(kind=RefKind.MESH_RECORD, id=FEVER))
    assert claim_view.qualifiers_hash == claim.payload["qualifiers_hash"]


def test_only_the_latest_validation_run_at_its_revision_may_be_applied():
    pl = EvolutionPipeline()
    lexical = _lexical(_doc(pl))
    pl.validate_all()
    run = pl.validations.latest_for(lexical.proposal_id)

    wrong_revision = pl.apply(lexical.proposal_id, expected_kg_revision=KG_REVISION - 1)
    assert wrong_revision.codes == ["VALIDATION_REVISION_MISMATCH"]
    unknown = pl.apply(lexical.proposal_id, validation_run_id="nope")
    assert unknown.codes == ["VALIDATION_RUN_NOT_FOUND"]

    # A newer run (revalidation) makes the old event stale: its own event will follow.
    pl.validator(kg=pl.graph.snapshot()).validate(lexical.proposal_id, reason="test")
    newer = pl.validations.latest_for(lexical.proposal_id)
    assert newer.validation_run_id == run.validation_run_id  # same inputs -> replayed, not a new run
    other = pl.validator(kg=kg_snapshot(revision=KG_REVISION + 1)).validate(lexical.proposal_id)
    assert other.result.validation_run_id != run.validation_run_id
    stale = pl.apply(lexical.proposal_id, validation_run_id=run.validation_run_id, expected_kg_revision=KG_REVISION)
    assert stale.codes == ["STALE_VALIDATION_RUN"]


def test_non_mutating_proposals_have_nothing_to_apply():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    review = one(pl.enrich(ext, [alignment("m1", "AMBIGUOUS", None, candidates=[
        {"target_uri": DENGUE, "retrieval_score": 0.8, "semantic_relation": "RELATED", "method": "embedding"}])]),
        UpdateAction.HUMAN_REVIEW)
    pl.validate_all()
    pl.approve(review.proposal_id)
    out = pl.apply(review.proposal_id)
    assert out.outcome is ApplyOutcome.UNPROCESSABLE and out.codes == ["NON_MUTATING_ACTION"]
    assert pl.graph.revision == KG_REVISION
