"""Contract tests for the module boundaries (§11). Share these with modules 2, 3, 5, 6."""

import json
from pathlib import Path

import pytest
from builders import DENGUE, ExtractionBuilder, alignment, sha
from pydantic import ValidationError

from medevolve.domain.enums import RefKind
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import concept_ref_from_uri
from medevolve.domain.schemas import AlignmentResult, ExtractionResult

ROOT = Path(__file__).resolve().parents[2]


def test_mention_must_reference_existing_evidence():
    ext = ExtractionBuilder()
    ext.mention("m1", "Dengue")
    data = ext.build().model_dump(mode="json")
    data["mentions"][0]["evidence_ids"] = ["ev_missing"]
    with pytest.raises(ValidationError, match="DANGLING_REFERENCE"):
        ExtractionResult.model_validate(data)


def test_extraction_is_module2_schema_2_0_only():
    data = ExtractionBuilder().build().model_dump(mode="json")
    with pytest.raises(ValidationError):
        ExtractionResult.model_validate({**data, "surprise": 1})
    with pytest.raises(ValidationError):
        ExtractionResult.model_validate({**data, "schema_version": "1.0"})
    # The chunk-level 1.0 shape (root chunk_id) is no longer accepted downstream.
    with pytest.raises(ValidationError):
        ExtractionResult.model_validate({**data, "chunk_id": "chunk_001"})


def test_evidence_quote_hash_must_match_the_quote():
    ext = ExtractionBuilder()
    ext.mention("m1", "Dengue")
    data = ext.build().model_dump(mode="json")
    data["evidence_spans"][0]["quote_hash"] = sha("something else")
    with pytest.raises(ValidationError, match="EVIDENCE_HASH_OR_LENGTH_MISMATCH"):
        ExtractionResult.model_validate(data)


@pytest.mark.parametrize(
    "mapping, target",
    [("EXACT", None), ("SYNONYM", None), ("NIL", DENGUE)],
)
def test_alignment_target_consistency(mapping, target):
    with pytest.raises(ValidationError):
        AlignmentResult.model_validate(
            {"alignment_run_id": "a", "mention_id": "m", "mesh_snapshot_id": "s", "kg_revision": 1,
             "mapping_type": mapping, "selected_target_uri": target}
        )


def test_alignment_selected_target_must_be_a_candidate():
    with pytest.raises(ValidationError, match="considered candidates"):
        alignment("m1", "EXACT", DENGUE, candidates=[
            {"target_uri": "mesh:OTHER", "retrieval_score": 0.5, "semantic_relation": "EXACT", "method": "x"}
        ])


def test_concept_uri_forms():
    assert concept_ref_from_uri("http://id.nlm.nih.gov/mesh/2026/D000001").id == "mesh:D000001"
    assert concept_ref_from_uri("mesh:D000001").kind is RefKind.MESH_RECORD
    assert concept_ref_from_uri("MEDE:LC:abc").kind is RefKind.LOCAL_CONCEPT
    with pytest.raises(ValueError):
        concept_ref_from_uri("umls:C0011311")


def _proposal_dict(**overrides):
    base = {
        "proposal_id": "p",
        "idempotency_key": sha("k"),
        "decision_key": sha("d"),
        "action": "ENRICH_DESCRIPTION",
        "subject_ref": {"kind": "DESCRIPTION_CANDIDATE", "id": "d1"},
        "target_ref": {"kind": "MESH_RECORD", "id": DENGUE},
        "payload": {"text": "x", "content_hash": sha("x"), "language": "vi", "description_type": "GENERAL"},
        "evidence_ids": ["ev_1"],
        "document_version_id": "dv",
        "extraction_run_id": "ext",
        "kg_revision_at_decision": 1,
        "mesh_snapshot_id": "s",
        "risk_hint": "MEDIUM",
        "decision_trace": {"rule_id": "r"},
        "model_metadata": {"policy_name": "n", "policy_version": "v", "config_hash": sha("c")},
    }
    base.update(overrides)
    return base


def test_proposal_cannot_carry_official_mesh_fields():
    bad_payload = {"text": "x", "content_hash": sha("x"), "language": "vi", "description_type": "GENERAL",
                   "official_scope_note": "overwrite"}
    with pytest.raises(ValidationError):
        UpdateProposal.model_validate(_proposal_dict(payload=bad_payload))


def test_merge_local_cannot_involve_mesh_records():
    payload = {"survivor_ref": {"kind": "MESH_RECORD", "id": DENGUE}, "merged_ref": {"kind": "LOCAL_CONCEPT", "id": "MEDE:LC:x"},
               "basis_alignment_run_id": "a", "semantic_relation": "EXACT"}
    with pytest.raises(ValidationError, match="only merge LocalConcepts"):
        UpdateProposal.model_validate(_proposal_dict(action="MERGE_LOCAL", payload=payload))


def test_mutating_proposal_requires_evidence():
    with pytest.raises(ValidationError, match="must cite evidence"):
        UpdateProposal.model_validate(_proposal_dict(evidence_ids=[]))


def test_payload_must_match_action():
    with pytest.raises(ValidationError):
        UpdateProposal.model_validate(_proposal_dict(action="LINK"))


def test_published_json_schemas_are_up_to_date():
    """Run `python scripts/export_schemas.py` after changing a contract model."""
    from scripts.export_schemas import MODELS

    for name, model in MODELS.items():
        path = ROOT / "schemas" / f"{name}.schema.json"
        assert path.exists(), f"missing {path}"
        assert json.loads(path.read_text(encoding="utf-8")) == model.model_json_schema(), f"{path.name} is stale"
