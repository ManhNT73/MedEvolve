"""Rule baseline (B3) + invariants. Includes §18.1 'Entity linking' and 'NIL' cases."""

from pathlib import Path

import pytest
from builders import VI_DENGUE_ALIAS, AlignmentHarness, alignment_kg, alignment_mesh
from pydantic import ValidationError

from medevolve.alignment import AlignmentPolicyConfig, load_alignment_config
from medevolve.domain.enums import AlignmentStatus, CandidateRelation, MappingType

ROOT = Path(__file__).resolve().parents[3]
DENGUE = "mesh:PLACEHOLDER_DENGUE"
LC_ID = "MEDE:LC:11111111-2222-3333-4444-555555555555"


@pytest.fixture
def h():
    return AlignmentHarness(kg=alignment_kg(lexical_terms=[VI_DENGUE_ALIAS]))


def test_record_preferred_term_is_exact(h):
    r = h.align("Dengue")
    assert (r.mapping_type, r.selected_target_uri, r.requires_review) == (MappingType.EXACT, DENGUE, False)
    sel = next(c for c in r.candidates if c.target_uri == DENGUE)
    assert sel.semantic_relation is CandidateRelation.EXACT
    assert sel.record_type == "DESCRIPTOR" and sel.label == "Dengue" and sel.matched_surface == "Dengue"


def test_entry_term_translation_and_local_alias_are_synonyms(h):
    assert h.align("Break Bone Fever").mapping_type is MappingType.SYNONYM
    zh = h.align("登革热", language="zh", mention_id="m_zh")
    assert (zh.mapping_type, zh.selected_target_uri) == (MappingType.SYNONYM, DENGUE)
    vi = h.align("sốt xuất huyết", mention_id="m_vi")
    assert (vi.mapping_type, vi.selected_target_uri, vi.requires_review) == (MappingType.SYNONYM, DENGUE, False)


def test_term_of_a_narrower_concept_is_not_a_synonym(h):
    r = h.align("Dengue Hemorrhagic Fever")
    assert r.mapping_type is MappingType.NARROWER
    assert r.selected_target_uri == DENGUE
    assert "SUBORDINATE_CONCEPT_TERM" in r.reason_codes


def test_term_shared_by_two_records_is_ambiguous(h):
    r = h.align("cold", entity_type="SYMPTOM_OR_SIGN")
    assert (r.mapping_type, r.selected_target_uri, r.requires_review) == (MappingType.AMBIGUOUS, None, True)
    assert r.alignment_status is AlignmentStatus.ABSTAINED
    assert {c.target_uri for c in r.candidates} >= {"mesh:PLACEHOLDER_COMMON_COLD", "mesh:PLACEHOLDER_COLD_TEMPERATURE"}


def test_entity_type_guard_blocks_same_name_different_kind(h):
    r = h.align("dengue", entity_type="PATHOGEN")
    assert r.mapping_type is MappingType.AMBIGUOUS and r.selected_target_uri is None
    assert "ENTITY_TYPE_INCOMPATIBLE" in r.reason_codes
    # Unknown entity types are not blocked (no evidence of incompatibility).
    assert h.align("Dengue", entity_type="NEW_TYPE_V2", mention_id="m2").mapping_type is MappingType.EXACT


def test_related_candidate_with_high_cosine_never_becomes_exact():
    """§18.1 Entity linking: `RELATED` with high cosine -> no exact link (Scenario B, §14.2)."""

    class Embedder:
        def identity(self):
            return {"kind": "fake-high-cosine"}

        def embed(self, texts):
            return [[1.0, 0.0] if t in ("sốt siêu vi", "Dengue") else [0.0, 1.0] for t in texts]

    config = AlignmentPolicyConfig.model_validate(
        {"retrieval": {"embedding": {"enabled": True, "model": "fake", "base_url": "http://fake"}}}
    )
    h = AlignmentHarness(config=config, embedder=Embedder())
    r = h.align("sốt siêu vi")
    dengue = next(c for c in r.candidates if c.target_uri == DENGUE)
    assert dengue.method_scores["embedding"] == 1.0  # the retriever is as sure as it can be...
    assert dengue.semantic_relation is CandidateRelation.UNKNOWN  # ...but that is not identity evidence
    assert r.mapping_type not in (MappingType.EXACT, MappingType.SYNONYM)
    assert r.selected_target_uri is None and r.requires_review
    assert "UNVERIFIED_CANDIDATES_ONLY" in r.reason_codes


def test_nil_never_forces_an_identifier():
    """§18.1 NIL: no candidate satisfying the conditions -> no ID is forced."""
    h = AlignmentHarness()
    r = h.align("头痛", entity_type="SYMPTOM_OR_SIGN", language="zh")
    assert (r.mapping_type, r.selected_target_uri, r.candidates) == (MappingType.NIL, None, [])
    # zh has (fixture) official terms, so this NIL is not just a language gap.
    assert not r.requires_review


def test_nil_in_a_language_without_official_terms_requests_review():
    r = AlignmentHarness().align("sốt siêu vi")
    assert r.mapping_type is MappingType.NIL and r.requires_review
    assert "CROSS_LINGUAL_RETRIEVAL_UNAVAILABLE" in r.reason_codes
    assert r.uncertainty_notes


def test_local_concept_label_and_polysemous_local_alias():
    kg = alignment_kg(
        local_concepts=[{"local_concept_id": LC_ID, "preferred_label": "sốt siêu vi", "language": "vi", "status": "PROVISIONAL"}],
        lexical_terms=[{"term_id": "lt_poly", "surface": "sốt", "lang": "vi",
                        "denotes": ["mesh:PLACEHOLDER_FEVER", "mesh:PLACEHOLDER_DENGUE"]}],
    )
    h = AlignmentHarness(kg=kg)
    r = h.align("sốt siêu vi")
    assert (r.mapping_type, r.selected_target_uri) == (MappingType.EXACT, LC_ID)
    assert next(c for c in r.candidates if c.target_uri == LC_ID).record_type == "LOCAL_CONCEPT"
    poly = h.align("sốt", entity_type="SYMPTOM_OR_SIGN", mention_id="m2")
    assert poly.mapping_type is MappingType.AMBIGUOUS and poly.selected_target_uri is None


def test_shipped_config_loads_and_guards_refuse_unsafe_values():
    config = load_alignment_config(ROOT / "configs/alignment_policy.yaml")
    assert config == AlignmentPolicyConfig()  # yaml and code defaults agree
    with pytest.raises(ValidationError, match="never become EXACT"):
        AlignmentPolicyConfig.model_validate({"adjudication": {"unverified_candidates_mapping": "EXACT"}})
    with pytest.raises(ValidationError, match="requires adjudication.agent.model"):
        AlignmentPolicyConfig.model_validate({"adjudication": {"kind": "llm_agent"}})
    with pytest.raises(ValidationError, match="exact_alias retrieval is mandatory"):
        AlignmentPolicyConfig.model_validate({"retrieval": {"methods": ["lexical"]}})
    with pytest.raises(ValidationError):
        AlignmentPolicyConfig.model_validate({"retrieval": {"embedding": {"enabled": True}}})


def test_unverified_candidates_may_be_configured_as_nil_but_never_link():
    config = AlignmentPolicyConfig.model_validate({"adjudication": {"unverified_candidates_mapping": "NIL"}})
    r = AlignmentHarness(config=config, mesh=alignment_mesh()).align("sot xuat huyet dengue")
    assert r.mapping_type is MappingType.NIL and r.selected_target_uri is None
    assert r.candidates  # candidate mappings are still recorded for the provisional concept


def test_agent_base_url_from_env_stays_out_of_identity(monkeypatch):
    from medevolve.alignment.agent import LLMAlignmentAgent
    from medevolve.alignment.service import build_chat_client

    data = load_alignment_config("configs/alignment_policy.9router.yaml").model_dump(mode="json")
    data["adjudication"]["agent"].update(base_url=None, base_url_env="BIO_ROUTER_BASE_URL", api_key_env="API_KEY_1")
    config = AlignmentPolicyConfig.model_validate(data)
    agent = config.adjudication.agent
    assert agent.base_url is None and agent.base_url_env == "BIO_ROUTER_BASE_URL"
    monkeypatch.setenv("API_KEY_1", "k")
    monkeypatch.setenv("BIO_ROUTER_BASE_URL", "http://10.0.0.1:20128/v1")
    client = build_chat_client(agent)
    assert str(client.client.base_url).startswith("http://10.0.0.1:20128/v1")
    identity = LLMAlignmentAgent(client, config).identity()
    assert identity["base_url_env"] == "BIO_ROUTER_BASE_URL" and "base_url" not in identity
    monkeypatch.delenv("BIO_ROUTER_BASE_URL")
    with pytest.raises(RuntimeError, match="BIO_ROUTER_BASE_URL"):
        build_chat_client(agent)
    with pytest.raises(ValidationError):
        AlignmentPolicyConfig.model_validate({"adjudication": {"agent": {"base_url": "http://a", "base_url_env": "X"}}})
