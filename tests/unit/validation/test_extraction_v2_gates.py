"""Module 5 gates on Module 2 ExtractionResult 2.0: document-level evidence and claim assertions."""

from builders import DENGUE, FEVER, ExtractionBuilder, FakeChat, Pipeline, alignment, judge_reply, one, tamper

from medevolve.domain.enums import GateId, UpdateAction, ValidationDecision
from medevolve.validation import JudgeConfig, LLMSemanticJudge


def _claim(pl: Pipeline, **claim_kwargs):
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2", evidence_text="Sốt xuất huyết Dengue có thể gây sốt ở trẻ em.",
              **claim_kwargs)
    return one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)]),
               UpdateAction.ENRICH_CLAIM)


def test_proposal_that_strengthens_the_modality_is_rejected():
    """"may cause" must not become "causes" between Module 2 and the KG."""
    pl = Pipeline()
    p = _claim(pl, modality="POSSIBLE")
    tamper(pl, p, payload={"modality": "ASSERTED"})
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "CLAIM_CHANGED_FROM_EXTRACTION" in out.result.gate(GateId.V1_EVIDENCE_SPAN).codes


def test_qualifier_scope_change_is_rejected():
    pl = Pipeline()
    p = _claim(pl, qualifiers={"POPULATION": "trẻ em"})
    moved = [{**q, "applies_to": "SUBJECT"} for q in p.payload["qualifiers"]]
    tamper(pl, p, payload={"qualifiers": moved})
    assert "QUALIFIERS_NOT_PRESERVED" in pl.validator().validate(p.proposal_id).result.reasons


def test_recommendation_needs_review_even_without_module4_flags():
    pl = Pipeline()
    p = _claim(pl, statement_kind="RECOMMENDATION")
    tamper(pl, p, review_flags=[], risk_hint="MEDIUM")
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert "MANDATORY_REVIEW_HIGH_RISK_CLAIM" in out.result.gate(GateId.V5_RISK).codes


def test_judge_sees_modality_and_structured_qualifiers():
    chat = FakeChat(judge_reply("SUPPORTS"))
    pl = Pipeline(judge=LLMSemanticJudge(chat, JudgeConfig(kind="llm", model="judge-x")))
    p = _claim(pl, modality="POSSIBLE", qualifiers={"POPULATION": "trẻ em"})
    pl.validator().validate(p.proposal_id)
    import json

    statement = json.loads(chat.calls[0][-1]["content"])["statement"]
    assert statement["modality"] == "POSSIBLE"
    assert statement["qualifiers"] == [{"type": "POPULATION", "value_text": "trẻ em", "applies_to": "CLAIM"}]


def test_evidence_is_checked_against_the_document_text_of_its_version():
    pl = Pipeline()
    p = _claim(pl)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.gate(GateId.V1_EVIDENCE_SPAN).status.value == "PASS"
    # Module 1 republishes a different normalized text under the same version: hashes no longer match.
    pl.upstream.add_document_text("dv_001", pl.upstream.get_document_text("dv_001").text.replace("trẻ em", "người lớn"))
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "EVIDENCE_HASH_MISMATCH" in out.result.reasons
