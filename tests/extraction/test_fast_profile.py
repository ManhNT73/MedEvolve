"""Section packing of units, reasoning_effort on router backends, router tool calls, M1 control view."""
import json
from dataclasses import replace

import httpx
import yaml

from medevolve.extraction.backends.openai_compatible import OpenAICompatibleBackend
from medevolve.extraction.config import load_profile
from medevolve.extraction.models import ControllerDraft
from medevolve.extraction.units import build_units
from medevolve.ingestion.controller import control_view
from medevolve.ingestion.models import Source
from medevolve.ingestion.network import PolicyGuard
from .support import prepared, router_profile

FAST = {'unit_packing': 'SECTION', 'backend': {'reasoning_effort': 'low'}}


def _primary_chars(units):
    return sum(s.document_end - s.document_start for u in units for s in u.segments if s.role == "PRIMARY")


def test_section_packing_partitions_the_text_with_fewer_units(lab):
    _, _, _, verified, _ = prepared(lab)
    single = build_units(verified, "run")
    packed = build_units(verified, "run", pack_bytes=100_000)
    source_size = sum(len(b.text) for b in verified.parsed.blocks)
    assert _primary_chars(single) == _primary_chars(packed) == source_size
    assert len(packed) < len(single)
    by_id = {c.chunk_id: c for c in verified.chunks}
    for unit in packed:
        # one section per unit; every segment is the normalized text at its offsets
        assert {tuple(by_id[c.chunk_id].section_path) for c in verified.chunks
                if any(c.start_char <= s.document_start < c.end_char for s in unit.segments)} == {tuple(unit.section_path)}
        for s in unit.segments:
            assert unit.text[s.unit_start:s.unit_end] == verified.parsed.text[s.document_start:s.document_end]
    # a budget below every chunk keeps one unit per chunk
    assert [u.text for u in build_units(verified, "run", pack_bytes=1)] == [u.text for u in single]


def test_packing_and_reasoning_effort_are_hashed_only_when_set(tmp_path):
    profile = load_profile()
    assert "unit_packing" not in profile.snapshot["config"]
    assert "reasoning_effort" not in profile.snapshot["config"]["backend"]
    packed = replace(profile, config=profile.config.model_copy(update={"unit_packing": "SECTION"}))
    assert packed.snapshot["config"]["unit_packing"] == "SECTION"
    assert packed.profile_hash != profile.profile_hash
    fast = load_profile(router_profile(tmp_path, FAST))
    assert fast.config.unit_packing == "SECTION" and fast.config.backend.reasoning_effort == "low"


def test_router_backend_sends_reasoning_effort_and_a_gemini_safe_tool_schema(tmp_path):
    backend = OpenAICompatibleBackend(load_profile(router_profile(tmp_path, FAST)), api_key="test",
                                      client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    body = backend.body([{"role": "user", "content": "x"}], ControllerDraft.model_json_schema(), "draft")
    assert body["reasoning_effort"] == "low" and "reasoning" not in body
    tool = backend.tool_body([{"role": "user", "content": "x"}], ControllerDraft.model_json_schema())
    assert tool["reasoning_effort"] == "low" and "response_format" not in tool
    assert all("Output contract" not in (m.get("content") or "") for m in tool["messages"])
    text = json.dumps(tool["tools"][0]["function"]["parameters"])
    assert '"discriminator"' not in text and '"const"' not in text and '"$ref"' not in text


def test_m1_control_view_shortens_lists_and_offers_progress_actions():
    observation = {"obligations": ["html_listing:https://h.example/list/"], "due_frontier": [], "due_frontier_count": 0,
                   "observed_urls": [f"https://h.example/a{i}" for i in range(300)], "reviews": [],
                   "recent_observations": [{"result": {"urls": list(range(100))}}]}
    view = control_view(observation)
    assert view["observed_urls_count"] == 300 and len(view["observed_urls"]) == 16
    assert len(view["recent_observations"][0]["result"]["urls"]) == 16
    assert view["next_step_options"] == [{"action": {"action": "DISCOVER_URLS", "channel": "html_listing", "endpoint": "https://h.example/list/"},
                                          "why": "clears obligation html_listing:https://h.example/list/"}]
    done = control_view({**observation, "obligations": []})
    assert done["next_step_options"][0]["action"] == {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}
    batch = control_view({**observation, "obligations": [], "due_frontier_count": 3})
    assert batch["next_step_options"][0]["action"] == {"action": "RUN_BATCH", "max_documents": 3}


def test_policy_guard_in_scope_follows_the_current_allowed_paths():
    registry = yaml.safe_load(open("configs/source_registry.yaml", encoding="utf-8"))
    source = Source.model_validate(next(s for s in registry["sources"] if s["source_id"] == "youmed_vi"))
    guard = PolicyGuard(source)
    assert guard.in_scope("https://youmed.vn/tin-tuc/phong-tranh-benh-cum-mua/")
    assert not guard.in_scope("https://youmed.vn/tin-tuc/benh-alzheimer-trieu-chung-chan-doan-va-dieu-tri/")
    assert not guard.in_scope(source.base_url)
    assert guard.in_scope(source.base_url, discovery=True)
    assert not guard.in_scope("https://other.example/tin-tuc/phong-tranh-benh-cum-mua/")


def test_router_controller_arguments_name_every_action_field_and_keep_only_the_chosen_ones():
    from medevolve.extraction.backends.openai_compatible import controller_arguments_schema, select_controller_arguments
    schema = controller_arguments_schema()
    assert {"unit_id", "draft_id", "error_report_id", "target_record_ids", "unresolved_ids", "report_id"} <= set(schema["properties"])
    assert "REPAIR_RECORDS: draft_id, error_report_id, target_record_ids" in schema["description"]
    args = {"action": "REPAIR_RECORDS", "reason_code": "FIX", "decision_summary": "s", "expected_postcondition": "p",
            "arguments": {"draft_id": "d1", "error_report_id": "e1", "target_record_ids": ["m1"], "unit_id": None, "report_id": "x"}}
    response = {"http_status": 200, "model": "bio", "finish_reason": "tool_calls",
                "tool_calls": [{"function": {"name": "take_extraction_action", "arguments": json.dumps(args)}}]}
    draft = ControllerDraft.model_validate_json(select_controller_arguments(response)["tool_calls"][0]["function"]["arguments"])
    assert draft.arguments.model_dump() == {"draft_id": "d1", "error_report_id": "e1", "target_record_ids": ["m1"]}
    missing = {**args, "arguments": {"unit_id": "u1"}}  # what bio sent under the anyOf schema: still refused
    response["tool_calls"][0]["function"]["arguments"] = json.dumps(missing)
    import pytest
    with pytest.raises(ValueError):
        ControllerDraft.model_validate_json(select_controller_arguments(response)["tool_calls"][0]["function"]["arguments"])
