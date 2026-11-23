"""Mention decisions: LINK / ENRICH_LEXICAL / open-world handling (§6.3, §7.2, §14.2, §18.1)."""

import pytest
from builders import DENGUE, FEVER, ExtractionBuilder, Harness, alignment, by_action, kg_snapshot, one
from pydantic import ValidationError

from medevolve.domain.enums import (
    MUTATING_ACTIONS,
    MappingType,
    ReasonCode,
    RefKind,
    ReviewFlag,
    RiskLevel,
    UpdateAction,
)
from medevolve.enrichment import EnrichmentPolicyConfig


def test_exact_mapping_new_vi_term_becomes_enrich_lexical_on_mesh_record():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE)])

    p = one(result, UpdateAction.ENRICH_LEXICAL)
    assert p.target_ref.kind is RefKind.MESH_RECORD and p.target_ref.id == DENGUE
    assert p.payload["surface"] == "Sốt xuất huyết Dengue"
    assert p.payload["origin"] == "MEDEVOLVE"
    assert p.risk_hint is RiskLevel.LOW
    assert p.status.value == "READY_FOR_VALIDATION"
    assert p.evidence_ids == ["ev_m1"]


def test_synonym_already_denoting_target_with_same_evidence_is_no_op():
    kg = kg_snapshot(
        lexical_terms=[
            {"term_id": "lt_1", "surface": "sốt xuất huyết", "lang": "vi", "denotes": [DENGUE], "evidence_ids": ["ev_m1"]}
        ]
    )
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt  xuất huyết")  # different case/whitespace -> same normalized surface
    result = Harness(kg).run(ext.build(), [alignment("m1", "SYNONYM", DENGUE)])

    p = one(result, UpdateAction.NO_OP)
    assert ReasonCode.ALREADY_REPRESENTED in p.decision_trace.reason_codes


def test_synonym_already_denoting_target_with_new_evidence_attaches_evidence_only():
    kg = kg_snapshot(
        lexical_terms=[
            {"term_id": "lt_1", "surface": "sốt xuất huyết", "lang": "vi", "denotes": [DENGUE], "evidence_ids": ["ev_old"]}
        ]
    )
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt xuất huyết")
    result = Harness(kg).run(ext.build(), [alignment("m1", "SYNONYM", DENGUE)])

    p = one(result, UpdateAction.ATTACH_EVIDENCE)
    assert p.payload["entity_ref"] == {"kind": "LEXICAL_TERM", "id": "lt_1"}
    assert p.payload["new_evidence_ids"] == ["ev_m1"]
    assert not by_action(result, UpdateAction.ENRICH_LEXICAL)


def test_existing_term_for_other_concept_gets_link_with_polysemy_flag():
    kg = kg_snapshot(
        lexical_terms=[{"term_id": "lt_9", "surface": "sốt", "lang": "vi", "denotes": [FEVER]}]
    )
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt")
    result = Harness(kg).run(ext.build(), [alignment("m1", "SYNONYM", DENGUE)])

    p = one(result, UpdateAction.LINK)
    assert p.payload["term_id"] == "lt_9"
    assert ReviewFlag.POLYSEMOUS_TERM in p.review_flags


def test_surface_equal_to_official_mesh_term_is_no_op():
    # A licensed Vietnamese translation term of the record (Module 2 2.0 has no `en` documents).
    kg = kg_snapshot(mesh_records=[{"mesh_uri": DENGUE, "terms": [{"label": "Dengue", "lang": "vi"}]}])
    ext = ExtractionBuilder(language="vi")
    ext.mention("m1", "dengue")
    result = Harness(kg).run(ext.build(), [alignment("m1", "EXACT", DENGUE)])
    p = one(result, UpdateAction.NO_OP)
    assert ReasonCode.ALREADY_OFFICIAL_MESH_TERM in p.decision_trace.reason_codes


def test_exact_target_missing_from_snapshot_goes_to_human_review():
    ext = ExtractionBuilder()
    ext.mention("m1", "bệnh X")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", "mesh:NOT_IN_SNAPSHOT")])
    p = one(result, UpdateAction.HUMAN_REVIEW)
    assert ReasonCode.TARGET_NOT_IN_KG_SNAPSHOT in p.decision_trace.reason_codes


@pytest.mark.parametrize("mapping", ["RELATED", "BROADER", "NARROWER"])
def test_non_equivalent_mapping_never_links_even_with_high_score(mapping):
    """§18.1 Entity linking: RELATED with high cosine must not create an exact link."""
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt cao", entity_type="SYMPTOM_OR_SIGN")
    result = Harness().run(ext.build(), [alignment("m1", mapping, FEVER, score=0.99)])

    actions = {p.action for p in result.proposals}
    assert UpdateAction.LINK not in actions and UpdateAction.ENRICH_LEXICAL not in actions
    p = one(result, UpdateAction.CREATE_PROVISIONAL)
    assert p.target_ref is None
    assert p.payload["candidate_mappings"][0]["target_uri"] == FEVER
    assert p.payload["candidate_mappings"][0]["semantic_relation"] == mapping
    assert p.payload["initial_status"] == "PROVISIONAL"


def test_nil_creates_provisional_concept_with_deterministic_id():
    ext = ExtractionBuilder()
    ext.mention("m1", "bệnh lạ")
    r1 = Harness().run(ext.build(), [alignment("m1", "NIL")])
    r2 = Harness().run(ext.build(), [alignment("m1", "NIL")])

    p1, p2 = one(r1, UpdateAction.CREATE_PROVISIONAL), one(r2, UpdateAction.CREATE_PROVISIONAL)
    assert p1.payload["proposed_local_concept_id"].startswith("MEDE:LC:")
    assert p1.payload["proposed_local_concept_id"] == p2.payload["proposed_local_concept_id"]
    assert p1.proposal_id == p2.proposal_id


def test_ambiguous_mapping_sot_sieu_vi_goes_to_review_and_keeps_candidates():
    """Scenario B / E2E-02: ambiguous term must not become an exact mapping."""
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    candidates = [
        {"target_uri": DENGUE, "retrieval_score": 0.81, "semantic_relation": "RELATED", "method": "embedding"},
        {"target_uri": FEVER, "retrieval_score": 0.77, "semantic_relation": "BROADER", "method": "lexical"},
    ]
    result = Harness().run(ext.build(), [alignment("m1", "AMBIGUOUS", None, candidates=candidates, requires_review=True)])

    assert [p.action for p in result.proposals] == [UpdateAction.HUMAN_REVIEW]
    p = result.proposals[0]
    assert not p.mutates_kg
    assert {c["target_uri"] for c in p.payload["candidate_mappings"]} == {DENGUE, FEVER}
    assert ReviewFlag.UPSTREAM_REVIEW_REQUESTED in p.review_flags


def test_nil_with_same_label_local_concept_already_present_goes_to_review():
    kg = kg_snapshot(
        local_concepts=[
            {"local_concept_id": "MEDE:LC:00000000-0000-0000-0000-000000000001", "preferred_label": "bệnh lạ", "language": "vi"}
        ]
    )
    ext = ExtractionBuilder()
    ext.mention("m1", "Bệnh lạ")
    result = Harness(kg).run(ext.build(), [alignment("m1", "NIL")])
    p = one(result, UpdateAction.HUMAN_REVIEW)
    assert ReasonCode.POSSIBLE_DUPLICATE_LOCAL_CONCEPT in p.decision_trace.reason_codes
    assert p.payload["candidate_change"]["action"] == "CREATE_PROVISIONAL"


def test_two_equivalent_local_concepts_produce_merge_local_high_risk():
    lc_a = "MEDE:LC:00000000-0000-0000-0000-00000000000a"
    lc_b = "MEDE:LC:00000000-0000-0000-0000-00000000000b"
    kg = kg_snapshot(
        local_concepts=[
            {"local_concept_id": lc_a, "preferred_label": "sốt virus", "language": "vi"},
            {"local_concept_id": lc_b, "preferred_label": "sốt vi rút", "language": "vi"},
        ]
    )
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt virus")
    candidates = [
        {"target_uri": lc_a, "retrieval_score": 0.95, "semantic_relation": "EXACT", "method": "exact_alias"},
        {"target_uri": lc_b, "retrieval_score": 0.9, "semantic_relation": "SYNONYM", "method": "embedding"},
    ]
    result = Harness(kg).run(ext.build(), [alignment("m1", "EXACT", lc_a, candidates=candidates)])

    merge = one(result, UpdateAction.MERGE_LOCAL)
    assert merge.risk_hint is RiskLevel.HIGH
    assert ReviewFlag.MERGE_REQUIRES_REVIEW in merge.review_flags
    assert merge.payload["survivor_ref"]["id"] == lc_a and merge.payload["merged_ref"]["id"] == lc_b


def test_same_surface_twice_in_batch_yields_one_change_and_a_duplicate_no_op():
    ext = ExtractionBuilder()
    ext.mention("m1", "Dengue xuất huyết")
    ext.mention("m2", "dengue  xuất huyết")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", DENGUE)])

    first = one(result, UpdateAction.ENRICH_LEXICAL)
    dup = one(result, UpdateAction.NO_OP)
    assert dup.payload["duplicate_of_proposal_id"] == first.proposal_id
    assert dup.payload["additional_evidence_ids"] == ["ev_m2"]


def test_alignment_requires_review_is_propagated_as_flag():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt Dengue")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE, requires_review=True)])
    assert ReviewFlag.UPSTREAM_REVIEW_REQUESTED in one(result, UpdateAction.ENRICH_LEXICAL).review_flags


def test_config_refuses_to_link_non_equivalent_mappings():
    actions = dict(EnrichmentPolicyConfig().mapping_type_actions)
    actions[MappingType.RELATED] = "LINK_OR_ENRICH_LEXICAL"
    with pytest.raises(ValidationError, match="only EXACT/SYNONYM"):
        EnrichmentPolicyConfig(mapping_type_actions=actions)


def test_no_proposal_ever_targets_official_mesh_fields():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE)])
    for p in result.proposals:
        assert "official_scope_note" not in str(p.payload)
        if p.mutates_kg and p.target_ref and p.target_ref.kind is RefKind.MESH_RECORD:
            assert p.action in MUTATING_ACTIONS - {UpdateAction.MERGE_LOCAL, UpdateAction.CREATE_PROVISIONAL}
