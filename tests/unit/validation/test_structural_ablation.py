"""Paper ablation "w/o validation (structural checks retained)": gate_profile=STRUCTURAL_ONLY_ABLATION."""

from builders import DENGUE, FEVER, ExtractionBuilder, Pipeline, alignment, auto_accept_config, make_source, one, tamper

from medevolve.domain.enums import ProposalStatus, UpdateAction
from medevolve.evaluation import Variant, validation_config_for
from medevolve.validation import ValidationPolicyConfig

S = ProposalStatus


def ablation(**overrides) -> ValidationPolicyConfig:
    return validation_config_for(Variant.WO_VALIDATION, ValidationPolicyConfig(**overrides))


def test_ablation_accepts_what_full_validation_sends_to_review():
    """Untrusted source, auto-accept off, high-risk claim, provisional concept: FULL defers all of it."""
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt cao", entity_type="SYMPTOM_OR_SIGN")
    ext.claim("c1", "m1", "HAS_RISK_FACTOR", "m2")
    aligns = [alignment("m1", "EXACT", DENGUE), alignment("m2", "NARROWER", FEVER)]
    untrusted = make_source(trust_tier="UNASSESSED", license_policy="UNVERIFIED")

    full = Pipeline(validation_config=ValidationPolicyConfig(), source=untrusted)
    result = full.enrich(ext, aligns)
    full.validate_all()
    assert {full.status_of(p.proposal_id) for p in result.proposals if p.mutates_kg and not p.depends_on} == {S.PENDING_REVIEW}

    ablated = Pipeline(validation_config=ablation(), source=untrusted)
    result = ablated.enrich(ext, aligns)
    outcomes = ablated.validate_all()
    create = one(result, UpdateAction.CREATE_PROVISIONAL)
    assert ablated.status_of(create.proposal_id) is S.ACCEPTED  # CREATE without review
    gates = {g.gate.value: g for g in outcomes[0].result.gates}
    assert gates["V4_SEMANTIC"].codes == ["ABLATION_STRUCTURAL_ONLY"]
    assert gates["V5_RISK"].status.value == "SKIPPED" and gates["V5_RISK"].disposition is None
    assert ablated.validation_config.policy_version.endswith("+structural-only-ablation")


def test_ablation_keeps_structural_rejections():
    pl = Pipeline(validation_config=ablation())
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi")
    p = one(pl.enrich(ext, [alignment("m1", "RELATED", DENGUE)]), UpdateAction.CREATE_PROVISIONAL)
    # Forged: the provisional concept claims an exact mapping (V3) — still rejected without validation.
    tamper(pl, p, payload={"source_mapping_type": "EXACT"})
    [out] = [o for o in pl.validate_all() if o.proposal.proposal_id == p.proposal_id]
    assert out.proposal.status is S.REJECTED and "EXACT_MAPPING_MUST_NOT_CREATE_CONCEPT" in out.result.reasons


def test_ablation_keeps_anchor_validity():
    pl = Pipeline(validation_config=ablation(**auto_accept_config().model_dump(exclude={"gate_profile"})))
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    p = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    pl.upstream.add_document_text(p.document_version_id, "văn bản khác hẳn, offset không còn khớp")
    [out] = pl.validate_all()
    assert out.proposal.status is S.REJECTED and "EVIDENCE_HASH_MISMATCH" in out.result.reasons
