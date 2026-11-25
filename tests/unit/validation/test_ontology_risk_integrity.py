"""V3 ontology, V5 risk policy, V6 graph integrity (§8.2, §8.4, §13.3, §18.1 Entity linking/NIL/Risk/Revision)."""

import copy

import pytest
from builders import (
    BASE_KG,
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
    make_source,
    one,
    tamper,
)
from pydantic import ValidationError

from medevolve.domain.refs import concept_ref_from_uri
from medevolve.persistence.memory import InMemoryKGSnapshot

from medevolve.domain.enums import (
    CorroborationStatus,
    GateId,
    ProposalStatus,
    RiskLevel,
    UpdateAction,
    ValidationDecision,
)
from medevolve.domain.errors import StaleSnapshotError
from medevolve.validation import JudgeConfig, LLMSemanticJudge, ValidationPolicyConfig

LC_A = "MEDE:LC:11111111-1111-5111-8111-111111111111"
LC_B = "MEDE:LC:22222222-2222-5222-8222-222222222222"


def _claim_pipeline(predicate: str, judge_verdict: str = "SUPPORTS"):
    pl = Pipeline(judge=LLMSemanticJudge(FakeChat(judge_reply(judge_verdict)), JudgeConfig(kind="llm", model="judge-x")))
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", predicate, "m2")
    result = pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)])
    return pl, one(result, UpdateAction.ENRICH_CLAIM)


# ------------------------------------------------------------------ V3


def test_related_candidate_with_high_score_never_becomes_a_link():
    """§18.1 Entity linking: RELATED with high cosine -> no exact link, even if a proposal claims one."""
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    # The alignment record actually said RELATED (score 0.99): the proposal upgraded it.
    pl.upstream.add_alignment(alignment("m1", "RELATED", DENGUE, score=0.99))
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "CANDIDATE_MATCH_UPGRADED_TO_EXACT" in out.result.reasons

    pl2 = Pipeline()
    ext2 = ExtractionBuilder()
    ext2.mention("m1", "sốt siêu vi")
    p2 = one(pl2.enrich(ext2, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    tamper(pl2, p2, payload={"mapping_type": "RELATED"})
    assert "NON_EXACT_MAPPING_CANNOT_LINK" in pl2.validator().validate(p2.proposal_id).result.reasons


def test_nil_creates_only_a_provisional_candidate_that_needs_review():
    """§18.1 NIL: no MeSH ID is forced; the provisional concept waits for a human (D5)."""
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    p = one(pl.enrich(ext, [alignment("m1", "NIL")]), UpdateAction.CREATE_PROVISIONAL)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert out.result.gate(GateId.V3_ONTOLOGY).codes == []
    assert p.target_ref is None and p.payload["proposed_local_concept_id"].startswith("MEDE:LC:")
    assert pl.events("proposal.accepted") == []


def test_provisional_id_must_be_the_deterministic_local_id():
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    p = one(pl.enrich(ext, [alignment("m1", "NIL")]), UpdateAction.CREATE_PROVISIONAL)
    tamper(pl, p, payload={"proposed_local_concept_id": LC_A})
    assert "PROVISIONAL_ID_NOT_DETERMINISTIC" in pl.validator().validate(p.proposal_id).result.reasons


def test_target_missing_from_current_snapshot_is_rejected():
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_DESCRIPTION)
    data = copy.deepcopy(BASE_KG)
    data["revision"] = KG_REVISION + 1
    data["mesh_records"] = [r for r in data["mesh_records"] if concept_ref_from_uri(r["mesh_uri"]) != p.target_ref]
    newer = InMemoryKGSnapshot(data)
    out = pl.validator(kg=newer).validate(p.proposal_id)
    assert "TARGET_NOT_IN_KG" in out.result.reasons


def test_predicate_outside_validation_policy_is_rejected_even_if_enrichment_allowed_it():
    pl, p = _claim_pipeline("ASSOCIATION")
    cfg = auto_accept_config(allowed_predicates=["HAS_SYMPTOM"], high_risk_predicates=[])
    out = pl.validator(config=cfg).validate(p.proposal_id)
    assert "PREDICATE_NOT_ALLOWED" in out.result.reasons


# ------------------------------------------------------------------ V5


def test_high_risk_claim_is_never_auto_accepted():
    """§18.1 Risk policy / E2E-03: treatment claim with a SUPPORTS judge still waits for a human."""
    pl, p = _claim_pipeline("TREATMENT_CONTEXT")
    out = pl.validator().validate(p.proposal_id)
    assert out.result.judge.verdict.value == "SUPPORTS"
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert out.result.risk_level is RiskLevel.HIGH
    assert "MANDATORY_REVIEW_HIGH_RISK_CLAIM" in out.result.review_reasons
    assert pl.events("proposal.accepted") == []
    assert len(pl.events("proposal.review.requested")) == 1


def test_low_risk_claim_still_needs_review_because_claims_are_not_auto_acceptable():
    pl, p = _claim_pipeline("HAS_SYMPTOM")
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert out.result.review_reasons == ["ACTION_REQUIRES_REVIEW"]


def test_merge_local_always_requires_review():
    kg = kg_snapshot(local_concepts=[
        {"local_concept_id": LC_A, "preferred_label": "sốt siêu vi", "language": "vi"},
        {"local_concept_id": LC_B, "preferred_label": "sốt vi rút", "language": "vi"},
    ])
    pl = Pipeline(kg)
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    result = pl.enrich(ext, [alignment("m1", "EXACT", LC_A, candidates=[
        {"target_uri": LC_A, "retrieval_score": 0.9, "semantic_relation": "EXACT", "method": "x"},
        {"target_uri": LC_B, "retrieval_score": 0.9, "semantic_relation": "SYNONYM", "method": "x"},
    ])])
    merge = one(result, UpdateAction.MERGE_LOCAL)
    out = pl.validator().validate(merge.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert "MANDATORY_REVIEW_MERGE_LOCAL" in out.result.review_reasons
    assert out.result.risk_level is RiskLevel.HIGH


def test_auto_accept_is_off_by_default():
    """§16.3 enable_auto_accept_for_low_risk: false."""
    pl = Pipeline(validation_config=ValidationPolicyConfig())
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert "AUTO_ACCEPT_DISABLED" in out.result.review_reasons


@pytest.mark.parametrize("overrides", [
    {"auto_accept_actions": ["MERGE_LOCAL"]},
    {"auto_accept_actions": ["CREATE_PROVISIONAL"]},
    {"auto_accept_actions": ["NO_OP"]},
    {"judge_dispositions": {"SUPPORTS": None, "REFUTES": "REJECTED", "INSUFFICIENT": "REJECTED",
                            "ABSTAIN": None, "ERROR": "PENDING_REVIEW"}},
    {"temporal_dispositions": {"CURRENT_UNCONFIRMED": None, "SUPERSEDED": None, "RETRACTED_BY_SOURCE": None,
                               "UNKNOWN": None}},
    {"high_risk_predicates": ["NOT_ALLOWED_PREDICATE"]},
])
def test_config_cannot_disable_mandatory_safeguards(overrides):
    with pytest.raises(ValidationError):
        ValidationPolicyConfig(**overrides)


# ------------------------------------------------------------------ V6


def test_change_already_in_newer_kg_revision_is_rejected_not_blindly_accepted():
    """§13.3: decided at r45, KG now r46 already holds the description -> re-check, reject duplicate."""
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_DESCRIPTION)
    newer = kg_snapshot(revision=KG_REVISION + 1, descriptions=[
        {"description_id": "desc_applied", "target": DENGUE, "text": "Mô tả ví dụ cho fixture.", "lang": "vi",
         "description_type": "DEFINITION"}
    ])
    out = pl.validator(kg=newer).validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "DUPLICATE_IN_KG" in out.result.reasons
    assert "KG_ADVANCED_SINCE_DECISION" in out.result.gate(GateId.V6_GRAPH_INTEGRITY).codes
    assert out.result.kg_revision_validated == KG_REVISION + 1


def test_validator_with_older_snapshot_refuses_and_mesh_snapshot_must_match():
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    with pytest.raises(StaleSnapshotError):
        pl.validator(kg=kg_snapshot(revision=KG_REVISION - 1)).validate(p.proposal_id)
    out = pl.validator(kg=kg_snapshot(mesh_snapshot_id="mesh-other")).validate(p.proposal_id)
    assert "MESH_SNAPSHOT_MISMATCH" in out.result.reasons


def test_duplicate_of_a_proposal_accepted_meanwhile_is_rejected():
    pl = Pipeline()
    e1 = ExtractionBuilder(run_id="ext_1", doc_version="dv_1", chunk="ch_1")
    e1.mention("m1", "Sốt xuất huyết Dengue")
    p1 = one(pl.enrich(e1, [alignment("m1", "EXACT", DENGUE, run_id="a1")]), UpdateAction.ENRICH_LEXICAL)
    pl.ledger.set_status(p1.proposal_id, ProposalStatus.REJECTED)  # no longer blocks Module 4 dedup
    e2 = ExtractionBuilder(run_id="ext_2", doc_version="dv_2", chunk="ch_2")
    e2.mention("m9", "Sốt xuất huyết Dengue")
    p2 = one(pl.enrich(e2, [alignment("m9", "EXACT", DENGUE, run_id="a2")]), UpdateAction.ENRICH_LEXICAL)
    assert p2.dedup_key == p1.dedup_key
    pl.ledger.set_status(p1.proposal_id, ProposalStatus.APPLIED)  # e.g. reopened, approved and applied
    out = pl.validator().validate(p2.proposal_id)
    assert "DUPLICATE_OF_ACCEPTED_PROPOSAL" in out.result.reasons


def _two_documents(cluster_b, *, copy: bool):
    """dv_1 (cluster_test) and dv_2 (src_b, cluster_b) propose the same description."""
    pl = Pipeline()
    pl.upstream.add_source(make_source(source_id="src_b", source_cluster_id=cluster_b))
    e1 = ExtractionBuilder(run_id="ext_1", doc_version="dv_1", chunk="ch_1")
    e1.mention("m1", "Sốt xuất huyết Dengue")
    e1.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    p1 = one(pl.enrich(e1, [alignment("m1", "EXACT", DENGUE, run_id="a1")]), UpdateAction.ENRICH_DESCRIPTION)
    e2 = ExtractionBuilder(run_id="ext_2", doc_version="dv_2", chunk="ch_2")
    context = None if copy else ("Bài tổng quan độc lập của một bệnh viện khác, viết lại toàn bộ nội dung "
                                 "về Sốt xuất huyết Dengue cùng nhiều đoạn giải thích riêng không trùng.")
    e2.mention("m2", "Sốt xuất huyết Dengue", context=context)
    e2.description("d2", "m2", "Mô tả ví dụ cho fixture.")
    pl.enrich(e2, [alignment("m2", "EXACT", DENGUE, run_id="a2")], source_id="src_b")
    return pl.validator().validate(p1.proposal_id)


def test_corroboration_requires_known_independent_sources():
    """§15.2 / D7: two documents count as independent only when their source clusters are known and differ;
    one publisher cluster is one source."""
    for cluster_b, expected in [("cluster_other", CorroborationStatus.CORROBORATED),
                                (None, CorroborationStatus.UNKNOWN),
                                ("cluster_test", CorroborationStatus.SINGLE_SOURCE)]:
        out = _two_documents(cluster_b, copy=False)
        assert out.result.checks.independent_corroboration is expected, cluster_b


def test_copied_document_is_not_independent_corroboration():
    """Paper §2: copied or near-duplicate documents do not count, even from another source cluster."""
    out = _two_documents("cluster_other", copy=True)
    assert out.result.checks.independent_corroboration is CorroborationStatus.SINGLE_SOURCE
    v6 = next(g for g in out.result.gates if g.gate.value == "V6_GRAPH_INTEGRITY")
    assert v6.details["independent_sources"] == [["dv_1", "dv_2"]]


def test_single_document_is_single_source():
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    assert pl.validator().validate(p.proposal_id).result.checks.independent_corroboration is (
        CorroborationStatus.SINGLE_SOURCE
    )
