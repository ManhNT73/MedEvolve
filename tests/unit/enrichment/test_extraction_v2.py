"""Module 4 on Module 2 ExtractionResult 2.0: assertion structure is kept, never flattened."""

from builders import DENGUE, FEVER, ExtractionBuilder, Harness, alignment, kg_snapshot, one

from medevolve.domain.enums import ReasonCode, ReviewFlag, RiskLevel, UpdateAction
from medevolve.domain.normalization import qualifiers_hash


def _claim(kg=None, **claim_kwargs):
    ext = ExtractionBuilder(language="vi")
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", claim_kwargs.pop("predicate", "HAS_SYMPTOM"), "m2", **claim_kwargs)
    return Harness(kg).run(ext.build(), [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)])


def test_claim_payload_keeps_assertion_and_structured_qualifiers():
    p = one(_claim(modality="POSSIBLE", qualifiers={"POPULATION": "trẻ em"}, attribution="WHO"), UpdateAction.ENRICH_CLAIM)
    pl = p.payload
    assert (pl["modality"], pl["statement_kind"], pl["author_stance"], pl["attribution"]) == (
        "POSSIBLE", "DESCRIPTIVE", "ASSERTS", "WHO")
    assert pl["qualifiers"] == [{"type": "POPULATION", "value_text": "trẻ em", "applies_to": "CLAIM",
                                 "evidence_ids": ["ev_c1"]}]
    # Qualifier evidence is part of what the proposal cites.
    assert "ev_c1" in p.evidence_ids


def test_legacy_dict_and_2_0_list_qualifiers_hash_the_same():
    assert qualifiers_hash({"population": "Trẻ  em"}) == qualifiers_hash(
        [{"type": "POPULATION", "value_text": "trẻ em", "applies_to": "CLAIM"}])
    assert qualifiers_hash([{"type": "POPULATION", "value_text": "trẻ em", "applies_to": "SUBJECT"}]) != \
        qualifiers_hash({"population": "trẻ em"})


def test_same_relation_with_another_modality_is_a_separate_related_claim():
    kg = kg_snapshot(claims=[{"claim_id": "claim_asserted", "subject": DENGUE, "predicate": "HAS_SYMPTOM",
                              "object": FEVER, "modality": "ASSERTED", "evidence_ids": ["ev_a"]}])
    p = one(_claim(kg, modality="POSSIBLE"), UpdateAction.ENRICH_CLAIM)
    assert p.payload["related_claim_ids"] == ["claim_asserted"]
    # Same modality -> the same claim: only new evidence is attached.
    one(_claim(kg, modality="ASSERTED"), UpdateAction.ATTACH_EVIDENCE)


def test_questions_and_hypotheses_are_not_stored_as_claims():
    for kwargs in ({"modality": "HYPOTHETICAL"}, {"statement_kind": "RESEARCH_QUESTION"}):
        p = one(_claim(**kwargs), UpdateAction.REJECT)
        assert ReasonCode.ASSERTION_NOT_STORABLE in p.decision_trace.reason_codes


def test_source_reported_recommendation_is_high_risk():
    p = one(_claim(statement_kind="RECOMMENDATION"), UpdateAction.ENRICH_CLAIM)
    assert p.risk_hint is RiskLevel.HIGH and ReviewFlag.HIGH_RISK_CLAIM in p.review_flags


def test_claim_the_author_refutes_is_flagged():
    p = one(_claim(author_stance="REFUTES"), UpdateAction.ENRICH_CLAIM)
    assert ReviewFlag.MIXED_EVIDENCE_STANCE in p.review_flags and p.risk_hint is RiskLevel.HIGH
    assert ReasonCode.AUTHOR_REFUTES_CLAIM in p.decision_trace.reason_codes


def test_refuting_evidence_link_is_flagged_and_recorded():
    p = one(_claim(stance="REFUTES"), UpdateAction.ENRICH_CLAIM)
    assert ReviewFlag.MIXED_EVIDENCE_STANCE in p.review_flags
    assert set(p.payload["evidence_stances"].values()) == {"REFUTES"}


def test_abbreviation_link_gives_term_type_and_all_mention_evidence_is_cited():
    ext = ExtractionBuilder()
    ext.mention("m_long", "Sốt xuất huyết Dengue", context="Sốt xuất huyết Dengue (SXHD) là bệnh truyền nhiễm.")
    ext.mention("m_abbr", "SXHD", context="Bệnh SXHD tăng vào mùa mưa.", abbreviation_of="m_long")
    ext.mentions[1]["evidence_ids"].append("ev_m_long")  # Module 2 may cite several spans for a mention
    result = Harness().run(ext.build(), [alignment("m_long", "EXACT", DENGUE), alignment("m_abbr", "EXACT", DENGUE)])
    abbr = next(p for p in result.proposals if p.subject_ref.id == "m_abbr")
    assert abbr.action is UpdateAction.ENRICH_LEXICAL and abbr.payload["term_type"] == "ABBREVIATION"
    assert abbr.evidence_ids == ["ev_m_abbr", "ev_m_long"]
