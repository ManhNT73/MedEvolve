"""V0 schema, V1 evidence span/fidelity, V2 provenance + temporal (§8.2, §18.1 Evidence/Multilingual/MeSH)."""

import unicodedata

from builders import DENGUE, FEVER, ExtractionBuilder, Pipeline, alignment, make_source, one, tamper

from medevolve.domain.enums import (
    GateId,
    GateStatus,
    ProposalStatus,
    TemporalStatus,
    UpdateAction,
    ValidationDecision,
)
from medevolve.validation import ValidationPolicyConfig


def _lexical(pl: Pipeline, surface="Sốt xuất huyết Dengue", context=None):
    ext = ExtractionBuilder()
    ext.mention("m1", surface, context=context)
    result = pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)])
    return ext, one(result, UpdateAction.ENRICH_LEXICAL)


def test_clean_lexical_proposal_passes_every_gate_and_is_accepted():
    pl = Pipeline()
    _, p = _lexical(pl)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.ACCEPTED
    assert pl.status_of(p.proposal_id) is ProposalStatus.ACCEPTED
    assert all(g.status in (GateStatus.PASS, GateStatus.SKIPPED) for g in out.result.gates)
    checks = out.result.checks
    assert checks.schema_valid and checks.evidence_grounded and checks.source_policy_passed
    assert checks.temporal_status is TemporalStatus.CURRENT_UNCONFIRMED
    [event] = pl.events("proposal.accepted")
    assert event["expected_kg_revision"] == pl.kg.revision and event["validation_run_id"] == out.result.validation_run_id


def test_span_that_does_not_match_source_text_rejects():
    """§18.1 Evidence: span không khớp text -> reject."""
    pl = Pipeline()
    ext, p = _lexical(pl)
    extraction = ext.build()
    forged = ext.document_text().replace("context", "kontext")
    pl.upstream.add_document_text(extraction.document_version_id, forged)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "EVIDENCE_HASH_MISMATCH" in out.result.gate(GateId.V1_EVIDENCE_SPAN).codes
    assert not out.result.checks.evidence_grounded
    assert pl.events("proposal.accepted") == []


def test_missing_source_text_or_extraction_rejects():
    pl = Pipeline()
    _, p = _lexical(pl)
    pl.upstream._texts.clear()
    out = pl.validator().validate(p.proposal_id)
    assert "SOURCE_TEXT_NOT_FOUND" in out.result.reasons

    pl2 = Pipeline()
    _, p2 = _lexical(pl2)
    pl2.upstream._extractions.clear()
    assert "EXTRACTION_NOT_FOUND" in pl2.validator().validate(p2.proposal_id).result.reasons


def test_mention_offsets_are_checked_against_the_document_text():
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mentions[0]["start_char"] += 1
    ext.mentions[0]["end_char"] += 1
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "MENTION_OFFSET_MISMATCH" in out.result.reasons


def test_vietnamese_combining_diacritics_use_code_points_without_renormalizing():
    """§18.1 Multilingual: NFD text keeps its own code-point offsets; re-normalizing breaks the quote."""
    surface = unicodedata.normalize("NFD", "Sốt xuất huyết Dengue")
    context = unicodedata.normalize("NFD", "Bệnh Sốt xuất huyết Dengue lây qua muỗi.")
    assert len(surface) > len(unicodedata.normalize("NFC", surface))
    pl = Pipeline()
    ext, p = _lexical(pl, surface=surface, context=context)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.gate(GateId.V1_EVIDENCE_SPAN).status is GateStatus.PASS
    assert out.result.decision is ValidationDecision.ACCEPTED

    # The same text silently converted to NFC no longer matches the pinned offsets/hashes.
    pl2 = Pipeline()
    ext2, p2 = _lexical(pl2, surface=surface, context=context)
    e2 = ext2.build()
    pl2.upstream.add_document_text(e2.document_version_id, unicodedata.normalize("NFC", ext2.document_text()))
    assert pl2.validator().validate(p2.proposal_id).result.decision is ValidationDecision.REJECTED


def test_chinese_without_spaces_validates_by_code_point():
    pl = Pipeline()
    ext = ExtractionBuilder(language="zh")
    ext.mention("m1", "登革热", context="登革热是由登革病毒引起的急性传染病。")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.ACCEPTED


def test_proposal_that_altered_the_extracted_surface_is_rejected():
    pl = Pipeline()
    _, p = _lexical(pl)
    tamper(pl, p, payload={"surface": "Dengue nặng"})
    out = pl.validator().validate(p.proposal_id)
    assert "PAYLOAD_SURFACE_MISMATCH" in out.result.reasons


def test_dropped_claim_qualifier_is_rejected():
    """§8.2 V4 'bỏ mất điều kiện': the proposal must keep every qualifier Module 2 extracted."""
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)]),
            UpdateAction.ENRICH_CLAIM)
    claim = ext.claims[0]
    evidence_id = claim["evidence_links"][0]["evidence_id"]
    claim["qualifiers"] = [{"type": "POPULATION", "surface": "trẻ em dưới 5 tuổi", "value_text": "trẻ em dưới 5 tuổi",
                            "applies_to": "CLAIM", "evidence_ids": [evidence_id]}]
    claim["evidence_links"].append({"evidence_id": evidence_id, "field_path": "qualifiers[0]", "role": "QUALIFIER",
                                    "stance": "SUPPORTS"})
    pl.upstream.add_extraction(ext.build())  # what Module 2 actually extracted
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "QUALIFIERS_NOT_PRESERVED" in out.result.reasons


def test_proposal_touching_official_mesh_fields_is_rejected_at_v0():
    """§18.1 MeSH immutability: a stored proposal that edits official_scope_note is rejected."""
    pl = Pipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_DESCRIPTION)
    tamper(pl, p, payload={"official_scope_note": "overwrite NLM text"})
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED
    assert "OFFICIAL_MESH_MUTATION" in out.result.reasons
    assert all(g.status is GateStatus.SKIPPED for g in out.result.gates if g.gate is not GateId.V0_SCHEMA)


def test_forged_proposal_id_is_rejected():
    pl = Pipeline()
    _, p = _lexical(pl)
    forged = p.model_copy(update={"proposal_id": "prop_forged"})
    pl.ledger._by_idem[p.idempotency_key] = forged
    pl.ledger._key_by_id["prop_forged"] = p.idempotency_key
    assert "PROPOSAL_ID_MISMATCH" in pl.validator().validate("prop_forged").result.reasons


def test_source_policy_rejects_unapproved_or_non_storable_sources():
    for override, code in [({"approved": False}, "SOURCE_NOT_APPROVED"),
                           ({"allow_store": False}, "SOURCE_STORAGE_NOT_ALLOWED"),
                           ({"trust_tier": "BLOCKED"}, "SOURCE_TIER_REJECTED")]:
        pl = Pipeline(source=make_source(**override))
        _, p = _lexical(pl)
        out = pl.validator().validate(p.proposal_id)
        assert out.result.decision is ValidationDecision.REJECTED, code
        assert code in out.result.reasons
        assert not out.result.checks.source_policy_passed


def test_unverified_licence_and_unassessed_tier_need_a_human():
    pl = Pipeline(source=make_source(trust_tier="UNASSESSED", license_policy="USER_OVERRIDE_UNVERIFIED: pilot"))
    _, p = _lexical(pl)
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert {"SOURCE_TIER_NOT_AUTO_ACCEPTED", "LICENSE_UNVERIFIED"} <= set(out.result.review_reasons)
    assert out.result.checks.source_policy_passed  # passed with review, not failed


def test_evidence_from_superseded_or_removed_versions():
    pl = Pipeline()
    _, p = _lexical(pl)
    pl.upstream.set_version_status("dv_001", "SUPERSEDED", superseded_by="dv_002")
    out = pl.validator().validate(p.proposal_id)
    assert out.result.decision is ValidationDecision.NEEDS_MORE_EVIDENCE
    assert out.result.checks.temporal_status is TemporalStatus.SUPERSEDED

    pl2 = Pipeline()
    _, p2 = _lexical(pl2)
    pl2.upstream.set_version_status("dv_001", "SOURCE_REMOVED")
    out2 = pl2.validator().validate(p2.proposal_id)
    assert out2.result.decision is ValidationDecision.REJECTED
    assert out2.result.checks.temporal_status is TemporalStatus.RETRACTED_BY_SOURCE


def test_unsupported_language_is_rejected():
    pl = Pipeline(validation_config=ValidationPolicyConfig(supported_languages=["vi"]))
    ext = ExtractionBuilder(language="zh")
    ext.mention("m1", "登革热", context="登革热是急性传染病。")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    assert "UNSUPPORTED_LANGUAGE" in pl.validator().validate(p.proposal_id).result.reasons
