"""Descriptions and claims (§7.2, §7.4, §14.1, §14.3, §8.4)."""

from builders import DENGUE, FEVER, ExtractionBuilder, Harness, alignment, by_action, kg_snapshot, one

from medevolve.domain.enums import ReasonCode, RefKind, ReviewFlag, RiskLevel, UpdateAction
from medevolve.enrichment import EnrichmentPolicyConfig


def test_scenario_a_vi_description_for_existing_mesh_record():
    """§14.1 / E2E-01: description attaches to the MeSH record, MeSH content untouched."""
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ, không phải thông tin y khoa đã xác minh.")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE)])

    p = one(result, UpdateAction.ENRICH_DESCRIPTION)
    assert p.target_ref.kind is RefKind.MESH_RECORD and p.target_ref.id == DENGUE
    assert p.payload["language"] == "vi" and p.payload["description_type"] == "DEFINITION"
    assert p.risk_hint is RiskLevel.MEDIUM
    assert not by_action(result, UpdateAction.CREATE_PROVISIONAL)  # no new disease node


def test_existing_description_same_content_is_no_op_or_attach():
    text = "Mô tả   ví dụ cho fixture."
    kg = kg_snapshot(
        descriptions=[
            {"description_id": "desc_1", "target": DENGUE, "text": "Mô tả ví dụ cho fixture.", "lang": "vi",
             "description_type": "DEFINITION", "evidence_ids": ["ev_x"]}
        ]
    )
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", text)
    result = Harness(kg).run(ext.build(), [alignment("m1", "EXACT", DENGUE)])

    assert not by_action(result, UpdateAction.ENRICH_DESCRIPTION)
    attach = one(result, UpdateAction.ATTACH_EVIDENCE)
    assert attach.payload["entity_ref"] == {"kind": "DESCRIPTION", "id": "desc_1"}


def test_description_of_new_concept_references_it_and_depends_on_its_create():
    """Paper §2: the concept is introduced by another proposal -> referenced directly, dependency order."""
    ext = ExtractionBuilder()
    ext.mention("m1", "bệnh lạ")
    ext.description("d1", "m1", "Mô tả bệnh lạ cho fixture.")
    extraction, alignments = ext.build(), [alignment("m1", "NIL")]

    h = Harness()
    first = h.run(extraction, alignments)
    create = one(first, UpdateAction.CREATE_PROVISIONAL)
    lc_id = create.payload["proposed_local_concept_id"]
    desc = one(first, UpdateAction.ENRICH_DESCRIPTION)
    assert desc.target_ref.kind is RefKind.LOCAL_CONCEPT and desc.target_ref.id == lc_id
    assert desc.depends_on == [create.proposal_id]
    assert ReasonCode.REFERENCES_PROPOSED_CONCEPT in desc.decision_trace.reason_codes
    assert not by_action(first, UpdateAction.VERIFY_MORE)

    # Module 6 applies the provisional concept -> new KG revision containing it. Re-running the batch
    # replays both decisions: nothing is re-decided, no second description proposal.
    h.kg = kg_snapshot(
        revision=46,
        local_concepts=[{"local_concept_id": lc_id, "preferred_label": "bệnh lạ", "language": "vi"}],
        lexical_terms=[{"term_id": "lt_new", "surface": "bệnh lạ", "lang": "vi", "denotes": [lc_id], "evidence_ids": ["ev_m1"]}],
    )
    second = h.run(extraction, alignments)
    assert desc in second.replayed_proposals and not second.new_proposals


def test_description_of_unresolvable_subject_waits_with_verify_more():
    """No concept at all (AMBIGUOUS -> human review): the description records what it waits on."""
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    ext.description("d1", "m1", "Mô tả sốt siêu vi cho fixture.")
    result = Harness().run(ext.build(), [alignment("m1", "AMBIGUOUS", None)])
    review = one(result, UpdateAction.HUMAN_REVIEW)
    wait = one(result, UpdateAction.VERIFY_MORE)
    assert wait.depends_on == [review.proposal_id]
    assert ReasonCode.SUBJECT_UNRESOLVED in wait.decision_trace.reason_codes
    assert wait.payload["candidate_change"]["action"] == "ENRICH_DESCRIPTION"


def test_description_citing_only_context_is_rejected_not_dropped():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Không có bằng chứng.", stance="CONTEXT_ONLY")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE)])
    p = one(result, UpdateAction.REJECT)
    assert ReasonCode.UNSUPPORTED_EXTRACTION in p.decision_trace.reason_codes


def _claim_setup(**claim_kwargs):
    ext = ExtractionBuilder(language="zh")
    ext.mention("m1", "登革热")
    ext.mention("m2", "发热", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", claim_kwargs.pop("predicate", "HAS_SYMPTOM"), "m2", **claim_kwargs)
    return ext.build(), [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)]


def test_resolved_claim_becomes_enrich_claim_with_concept_endpoints():
    extraction, alignments = _claim_setup()
    result = Harness().run(extraction, alignments)
    p = one(result, UpdateAction.ENRICH_CLAIM)
    assert p.payload["subject_ref"] == {"kind": "MESH_RECORD", "id": DENGUE}
    assert p.payload["object_ref"] == {"kind": "MESH_RECORD", "id": FEVER}
    assert p.payload["epistemic_status"] == "SOURCE_REPORTED"
    assert p.risk_hint is RiskLevel.MEDIUM


def test_high_risk_predicate_is_flagged_high():
    extraction, alignments = _claim_setup(predicate="TREATMENT_CONTEXT")
    p = one(Harness().run(extraction, alignments), UpdateAction.ENRICH_CLAIM)
    assert p.risk_hint is RiskLevel.HIGH
    assert ReviewFlag.HIGH_RISK_CLAIM in p.review_flags


def test_claim_citing_only_context_is_rejected():
    """2.0: a claim whose evidence links are all CONTEXT_ONLY has no direct support (§5.4)."""
    extraction, alignments = _claim_setup(stance="CONTEXT_ONLY")
    p = one(Harness().run(extraction, alignments), UpdateAction.REJECT)
    assert ReasonCode.UNSUPPORTED_EXTRACTION in p.decision_trace.reason_codes


def test_claim_with_predicate_outside_enrichment_set_is_rejected():
    # Module 2's registry already limits predicates; Module 4 may narrow it further.
    config = EnrichmentPolicyConfig(allowed_predicates=["HAS_SYMPTOM"], high_risk_predicates=[])
    extraction, alignments = _claim_setup(predicate="ASSOCIATION")
    p = one(Harness(config=config).run(extraction, alignments), UpdateAction.REJECT)
    assert ReasonCode.PREDICATE_NOT_ALLOWED in p.decision_trace.reason_codes


def test_scenario_c_same_spo_different_qualifiers_is_a_separate_related_claim():
    kg = kg_snapshot(
        claims=[
            {"claim_id": "claim_1", "subject": DENGUE, "predicate": "HAS_SYMPTOM", "object": FEVER,
             "qualifiers": {"population": "trẻ em"}, "evidence_ids": ["ev_a"]}
        ]
    )
    extraction, alignments = _claim_setup(qualifiers={"population": "người lớn"})
    p = one(Harness(kg).run(extraction, alignments), UpdateAction.ENRICH_CLAIM)
    assert p.payload["related_claim_ids"] == ["claim_1"]
    assert ReviewFlag.POTENTIAL_CONFLICT not in p.review_flags


def test_same_spo_and_qualifiers_opposite_polarity_is_flagged_conflict():
    kg = kg_snapshot(
        claims=[{"claim_id": "claim_1", "subject": DENGUE, "predicate": "HAS_SYMPTOM", "object": FEVER,
                 "polarity": "POSITIVE", "evidence_ids": ["ev_a"]}]
    )
    extraction, alignments = _claim_setup(polarity="NEGATIVE")
    p = one(Harness(kg).run(extraction, alignments), UpdateAction.ENRICH_CLAIM)
    assert p.payload["conflicting_claim_ids"] == ["claim_1"]
    assert ReviewFlag.POTENTIAL_CONFLICT in p.review_flags
    assert p.risk_hint is RiskLevel.HIGH


def test_identical_claim_with_new_evidence_only_attaches_evidence():
    kg = kg_snapshot(
        claims=[{"claim_id": "claim_1", "subject": DENGUE, "predicate": "HAS_SYMPTOM", "object": FEVER, "evidence_ids": ["ev_a"]}]
    )
    extraction, alignments = _claim_setup()
    result = Harness(kg).run(extraction, alignments)
    assert not by_action(result, UpdateAction.ENRICH_CLAIM)
    attach = one(result, UpdateAction.ATTACH_EVIDENCE)
    assert attach.payload["entity_ref"] == {"kind": "MEDICAL_CLAIM", "id": "claim_1"}


def test_claim_on_narrower_mention_targets_its_provisional_concept_and_adds_a_typed_relation():
    """Paper §2: NARROWER is not identity: 'sốt cao' gets its own concept, a typed relation to Fever,
    and the claim references that concept; both depend on the CREATE (dependency order)."""
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt cao", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE), alignment("m2", "NARROWER", FEVER)])

    create = one(result, UpdateAction.CREATE_PROVISIONAL)
    lc = {"kind": "LOCAL_CONCEPT", "id": create.payload["proposed_local_concept_id"]}
    relation = one(result, UpdateAction.LINK_RELATION)
    assert relation.payload["source_ref"] == lc and relation.payload["relation"] == "NARROWER"
    assert relation.target_ref.id == FEVER and relation.depends_on == [create.proposal_id]
    claim = one(result, UpdateAction.ENRICH_CLAIM)
    assert claim.payload["subject_ref"]["id"] == DENGUE and claim.payload["object_ref"] == lc
    assert claim.depends_on == [create.proposal_id]
    # Never an identity link to Fever.
    assert not [p for p in result.proposals if p.action in (UpdateAction.LINK, UpdateAction.ENRICH_LEXICAL)
                and p.target_ref and p.target_ref.id == FEVER]
