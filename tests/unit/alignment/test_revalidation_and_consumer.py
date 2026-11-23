"""MeSH snapshot update -> affected alignments (§9.4, §14.5, E2E-06); at-least-once consumer (§13.2)."""

import copy
import json

from builders import ALIGNMENT_FIXTURES, AlignmentHarness, ScriptedChat, agent_config, alignment_kg, alignment_mesh
from test_service import DOC, m2_result

from medevolve.alignment.revalidation import affected_alignments
from medevolve.domain.enums import MappingType
from medevolve.mesh import diff_snapshots, mesh_snapshot_from_data
from medevolve.persistence.memory import InMemoryProcessedEvents


def next_release():
    """Next fixture release: Fever deactivated, Dengue tree moved, a Vietnamese term added to Common Cold."""
    data = json.loads((ALIGNMENT_FIXTURES / "mesh_snapshot.json").read_text(encoding="utf-8"))
    data = copy.deepcopy(data)
    data["mesh_snapshot_id"] = "mesh-2026-snapshot-B"
    records = {r["mesh_id"]: r for r in data["records"]}
    records["PLACEHOLDER_FEVER"]["active"] = False
    records["PLACEHOLDER_DENGUE"]["tree_numbers"] = ["C01.925.271"]
    records["PLACEHOLDER_COMMON_COLD"]["concepts"][0]["terms"].append({"label": "cảm lạnh", "lang": "vi", "source": "FIXTURE_TRANSLATION"})
    return mesh_snapshot_from_data(data)


def test_snapshot_diff():
    diff = diff_snapshots(alignment_mesh(), next_release())
    assert diff["deactivated"] == ["mesh:PLACEHOLDER_FEVER"]
    assert diff["tree_changed"] == ["mesh:PLACEHOLDER_DENGUE"]
    assert diff["terms_changed"] == ["mesh:PLACEHOLDER_COMMON_COLD"]
    assert diff["removed"] == diff["added"] == []


def test_mesh_update_flags_affected_alignments_without_remapping():
    old, new = alignment_mesh(), next_release()
    h = AlignmentHarness(mesh=old)
    fever = h.align("Fever", "SYMPTOM_OR_SIGN", mention_id="m_fever")
    dengue = h.align("Dengue", mention_id="m_dengue")
    cold = h.align("cảm lạnh", mention_id="m_cold")
    covid = h.align("COVID-19", mention_id="m_covid")
    assert cold.mapping_type is MappingType.NIL

    affected = {a.mention_id: a for a in affected_alignments(h.repository.all(), old, new)}
    assert affected["m_fever"].selected_target_invalid and "SELECTED_TARGET_DEACTIVATED" in affected["m_fever"].reasons
    assert affected["m_dengue"].reasons == ("SELECTED_TARGET_TREE_CHANGED",) and not affected["m_dengue"].selected_target_invalid
    assert affected["m_cold"].reasons == ("NEW_TERM_MATCHES_SURFACE",)
    assert "m_covid" not in affected
    # Stored runs are untouched; re-aligning on the new snapshot creates new runs.
    assert h.repository.get(fever.alignment_run_id).result == fever
    h2 = AlignmentHarness(mesh=new, kg=alignment_kg(new))
    h2.repository = h.repository
    again = h2.align("cảm lạnh", mention_id="m_cold")
    assert again.alignment_run_id != cold.alignment_run_id and again.mapping_type is MappingType.SYNONYM
    assert again.mesh_snapshot_id == "mesh-2026-snapshot-B" and covid.mesh_snapshot_id == "mesh-2026-snapshot-A"


def test_consumer_skips_redelivery_and_retries_partial_failures():
    import httpx

    processed = InMemoryProcessedEvents()
    chat = ScriptedChat(httpx.ConnectError("down"))
    h = AlignmentHarness(config=agent_config(), chat_client=chat)
    first = h.service().consume_extraction_completed("evt_1", m2_result(), processed, document_text=DOC)
    assert not first.complete and not processed.is_processed("alignment-worker", "evt_1")

    # Provider back: redelivery aligns the remaining mentions and marks the event processed.
    def nil(messages):
        return {"action": "DECIDE", "mapping_type": "NIL", "selected_candidate_id": None, "judgements": [],
                "reason": "No candidate has this meaning.", "uncertainties": []}

    chat.replies.extend([nil] * 3)
    second = h.service().consume_extraction_completed("evt_1", m2_result(), processed, document_text=DOC)
    assert second.complete and processed.is_processed("alignment-worker", "evt_1")
    assert len(h.events()) == 1
    calls = len(chat.calls)
    assert h.service().consume_extraction_completed("evt_1", m2_result(), processed, document_text=DOC) is None
    assert len(chat.calls) == calls
