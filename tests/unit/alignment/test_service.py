"""Module 3 service: idempotent replay, snapshot pinning, event, and both upstream shapes."""

import hashlib

import pytest
from builders import (
    VI_DENGUE_ALIAS,
    AlignmentHarness,
    ExtractionBuilder,
    align_request,
    alignment_kg,
    alignment_mesh,
)

from medevolve.alignment import AlignmentPolicyConfig, requests_from_document_extraction
from medevolve.alignment.inputs import context_window
from medevolve.domain.errors import ContractViolation, StaleSnapshotError
from medevolve.domain.events import AlignmentCompleted
from medevolve.domain.enums import MappingType
from medevolve.domain.schemas import AlignmentResult
from medevolve.extraction.models import ExtractionResult as M2Result

DENGUE = "mesh:PLACEHOLDER_DENGUE"
KW = dict(extraction_run_id="ext_align", document_version_id="dv_align")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_same_input_replays_the_stored_run():
    h = AlignmentHarness(kg=alignment_kg(lexical_terms=[VI_DENGUE_ALIAS]))
    reqs = [align_request("sốt xuất huyết"), align_request("Fever", "SYMPTOM_OR_SIGN", mention_id="m2")]
    first = h.service().align_requests(reqs, **KW)
    second = h.service().align_requests(reqs, **KW)
    assert len(first.new_records) == 2 and second.new_records == []
    assert sorted(second.replayed_run_ids) == sorted(r.alignment_run_id for r in first.results)
    assert [r.model_dump() for r in first.results] == [r.model_dump() for r in second.results]
    # Same set of runs -> same event id -> one event under at-least-once delivery.
    assert first.event.event_id == second.event.event_id and len(h.events()) == 1
    event = AlignmentCompleted.model_validate(h.events()[0])
    assert event.mention_count == 2 and event.kg_revision == 45 and event.nil_count == 0


def test_run_id_derives_from_a_key_over_every_input():
    h = AlignmentHarness()
    r = h.align("Dengue")
    assert r.alignment_key and len(r.alignment_key) == 64
    base = h.service().alignment_key(align_request("Dengue"))
    # New KG revision -> a new run (the local layer may have changed).
    h.kg = alignment_kg(revision=46)
    assert h.service().alignment_key(align_request("Dengue")) != base
    h.kg = alignment_kg()
    # Different context or policy -> a new run.
    assert h.service().alignment_key(align_request("Dengue", context="Dengue ...")) != base
    other = AlignmentPolicyConfig(policy_version="alignment-v2")
    assert h.service(config=other).alignment_key(align_request("Dengue")) != base


def test_mesh_snapshot_must_match_the_kg_projection():
    with pytest.raises(StaleSnapshotError, match="not the one KG"):
        AlignmentHarness(mesh=alignment_mesh("mesh-other"), kg=alignment_kg(alignment_mesh())).service()


def test_unsupported_language_is_aligned_but_reviewed():
    r = AlignmentHarness().align("Dengue", language="mixed")
    assert r.mapping_type is MappingType.EXACT and r.requires_review
    assert "UNSUPPORTED_LANGUAGE" in r.reason_codes


def test_published_result_satisfies_the_shared_contract():
    r = AlignmentHarness().align("Dengue")
    again = AlignmentResult.model_validate(r.model_dump(mode="json"))
    assert again == r
    sel = next(c for c in r.candidates if c.target_uri == r.selected_target_uri)
    # Retrieval score and adjudication certainty are separate fields (§6.3), never combined.
    assert sel.retrieval_score is not None and sel.adjudication_certainty is not None
    assert [c.retrieval_rank for c in r.candidates] == list(range(1, len(r.candidates) + 1))


def test_contract_rejects_duplicate_candidates():
    data = AlignmentHarness().align("Dengue").model_dump(mode="json")
    data["candidates"].append(data["candidates"][0])
    with pytest.raises(ValueError, match="duplicate candidate target_uri"):
        AlignmentResult.model_validate(data)


def test_context_window_is_code_point_based():
    text = "Trẻ em bị sốt xuất huyết Dengue (SXHD) vào mùa mưa."
    start = text.index("SXHD")
    window, offset = context_window(text, start, start + 4, 20)
    assert len(window) == 20 and window[offset : offset + 4] == "SXHD"
    assert context_window("abc", 0, 3, 2) == ("abc", 0)


# ------------------------------------------------------- Module 2 (2.0)

DOC = "Sốt xuất huyết Dengue (SXHD) là bệnh truyền nhiễm. Trẻ em bị sốt cao."
ARTIFACT = "artifact://sha256/" + "0" * 64


def m2_result(doc: str = DOC, *, abbreviation: bool = True) -> M2Result:
    sentence = doc[: doc.index(".") + 1]
    second_start = doc.index("Trẻ")
    second = doc[second_start:]

    def span(evidence_id, start, end):
        quote = doc[start:end]
        return {"evidence_id": evidence_id, "document_version_id": "dv_m2", "start_char": start, "end_char": end,
                "quote": quote, "quote_hash": sha(quote), "origin_chunk_ids": ["chunk_1"], "block_ids": ["block_1"],
                "raw_locators": [{"artifact_uri": ARTIFACT, "type": "XPATH", "value": "/html/body/p[1]",
                                  "parser_version": "html-v1", "mapping_version": "map-v1"}]}

    def mention(mention_id, surface, entity_type, evidence_id, after=0):
        start = doc.index(surface, after)
        return {"mention_id": mention_id, "surface": surface, "entity_type": entity_type, "language": "vi",
                "start_char": start, "end_char": start + len(surface), "origin_chunk_ids": ["chunk_1"],
                "evidence_ids": [evidence_id]}

    mentions = [mention("m_dengue", "Sốt xuất huyết Dengue", "DISEASE_OR_SYNDROME", "ev_1"),
                mention("m_abbr", "SXHD", "DISEASE_OR_SYNDROME", "ev_1"),
                mention("m_fever", "sốt cao", "SYMPTOM_OR_SIGN", "ev_2", second_start)]
    links = [{"mention_link_id": "ml_1", "from_mention_id": "m_abbr", "link_type": "ABBREVIATION_OF",
              "to_mention_id": "m_dengue", "evidence_ids": ["ev_1"]}] if abbreviation else []
    return M2Result.model_validate({
        "extraction_run_id": "ext_m2", "document_version_id": "dv_m2", "source_id": "src_m2", "language": "vi",
        "input_manifest_hash": sha("in"), "chunk_manifest_hash": sha("chunks"), "extraction_profile_hash": sha("profile"),
        "mentions": mentions, "mention_links": links,
        "descriptions": [{"description_candidate_id": "d_1", "subject_mention_id": "m_dengue", "text": sentence,
                          "description_type": "DEFINITION", "language": "vi",
                          "evidence_links": [{"evidence_id": "ev_1", "field_path": "text", "role": "CONTEXT", "stance": "SUPPORTS"}]}],
        "claims": [],
        "evidence_spans": [span("ev_1", 0, len(sentence)), span("ev_2", second_start, second_start + len(second))],
        "coverage": {"required_units": 1, "passed_units": 1, "empty_valid_units": 0, "unresolved_units": 0},
        "gate_report": {"status": "PASS", "issues": []}, "uncertainty_notes": [],
        "model_metadata": {"provider": "stub", "model_id": "stub", "model_revision": "v1", "prompt_hash": sha("p"),
                           "examples_hash": sha("e"), "schema_hash": sha("s"), "registry_hash": sha("r"),
                           "parameters": {}, "tool_versions": {}, "trace_uri": ARTIFACT},
    })


def test_module2_result_context_from_document_text_or_evidence_quotes():
    result = m2_result()
    with_doc = {r.mention_id: r for r in requests_from_document_extraction(result, document_text=DOC)}
    assert with_doc["m_abbr"].context_source == "DOCUMENT_TEXT"
    abbr = with_doc["m_abbr"]
    assert abbr.context[abbr.context_mention_start:abbr.context_mention_start + 4] == "SXHD"
    assert abbr.expansions[0].surface == "Sốt xuất huyết Dengue"
    assert with_doc["m_dengue"].hints[0].kind == "DESCRIPTION"
    quotes = {r.mention_id: r for r in requests_from_document_extraction(result)}
    assert quotes["m_fever"].context_source == "EVIDENCE_QUOTE" and quotes["m_fever"].context.startswith("Trẻ em")
    with pytest.raises(ContractViolation, match="not the surface"):
        requests_from_document_extraction(result, document_text=DOC.replace("SXHD", "SXHX"))


def test_module2_abbreviation_is_aligned_through_its_long_form():
    kg = alignment_kg(lexical_terms=[{**VI_DENGUE_ALIAS, "surface": "sốt xuất huyết dengue"}])
    h = AlignmentHarness(kg=kg)
    batch = h.service().align_document_extraction(m2_result(), document_text=DOC)
    by_mention = {r.mention_id: r for r in batch.results}
    assert by_mention["m_abbr"].mapping_type is MappingType.SYNONYM
    assert by_mention["m_abbr"].selected_target_uri == DENGUE
    assert by_mention["m_abbr"].extraction_run_id == "ext_m2"
    assert batch.event.extraction_schema_version == "2.0" and batch.event.mention_count == 3
    # Without the Module 2 link the bare abbreviation has no identity evidence.
    no_link = AlignmentHarness(kg=kg).service().align_document_extraction(m2_result(abbreviation=False), document_text=DOC)
    assert {r.mention_id: r for r in no_link.results}["m_abbr"].mapping_type is not MappingType.SYNONYM


# ------------------------------------------- same 2.0 result feeds Module 4


def test_builder_result_aligns_with_document_text_and_feeds_module4():
    from builders import Harness

    ext = ExtractionBuilder()
    ext.mention("m1", "sốt xuất huyết", context="Bệnh sốt xuất huyết lây qua muỗi.")
    ext.mention("m2", "Fever", "SYMPTOM_OR_SIGN", context="Fever is common.")
    extraction = ext.build()
    kg = alignment_kg(lexical_terms=[VI_DENGUE_ALIAS])
    h = AlignmentHarness(kg=kg)
    batch = h.service().align_document_extraction(extraction, document_text=ext.document_text())
    assert batch.complete and [r.mention_id for r in batch.results] == ["m1", "m2"]
    record = h.repository.get(batch.results[0].alignment_run_id)
    assert record.request.context_source == "DOCUMENT_TEXT" and "muỗi" in record.request.context
    assert batch.event.extraction_schema_version == "2.0"
    # Module 4 takes the same 2.0 result and these alignments, no conversion in between.
    proposals = Harness(kg).run(extraction, batch.results)
    assert {p.subject_ref.id for p in proposals.proposals} == {"m1", "m2"}
    with pytest.raises(ContractViolation):
        h.service().align_document_extraction(extraction, document_text="x" * 200)
