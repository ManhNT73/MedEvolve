"""Provider response failures must be observable, bounded, and never executable."""
import json

import httpx
import pytest

from medevolve.ingestion.controller import OpenRouterController, run_agent
from medevolve.ingestion.models import ControllerDraft, LLMConfig, canonical
from medevolve.ingestion.network import AcquisitionError, Budget


def draft(action):
    return ControllerDraft(action=action, reason_code="TEST", decision_summary="Fixture decision",
                           expected_postcondition="Measured tool result", objective="Acquire fixture",
                           discovery_channels=["rss"], completion_checks=["No outstanding work"])


def response(arguments, *, finish_reason="tool_calls", tokens=100):
    return {"id": "generation-test", "choices": [{"finish_reason": finish_reason, "message": {
        "tool_calls": [{"id": "native-tool-id", "type": "function", "function": {
            "name": "take_action", "arguments": canonical(arguments).decode()}}],
        "reasoning": "PRIVATE_REASONING_MUST_NOT_BE_SAVED"}}], "usage": {"total_tokens": tokens, "cost": .001}}


def controller_for(lab, responses, **options):
    _, pipeline, source, _ = lab
    pipeline.experiment.limits.max_cost_usd = 1
    pipeline.experiment.llm = LLMConfig(model="test/model", provider="test", max_cost_usd=1,
        input_price_per_million=1, output_price_per_million=2, prompt_version="monitoring-acquisition-v5",
        tool_choice_mode="auto", send_parallel_tool_calls=False, reasoning_enabled=False, **options)
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    bodies = []
    sequence = iter(responses)
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test/model", "supported_parameters": ["tools", "reasoning"], "reasoning": {"mandatory": False}}]})
        body = json.loads(request.content)
        bodies.append(body)
        assert body["reasoning"] == {"enabled": False, "exclude": True}
        item = next(sequence)
        return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)
    controller = OpenRouterController(pipeline, client=httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handle)), api_key="sk-or-v1-secret")
    return pipeline, run, controller, bodies


@pytest.mark.parametrize("bad,expected", [
    (response({"action": {"action": "RUN_BATCH", "unknown_argument": 1}}), "MODEL_SCHEMA_INVALID"),
    ({"choices": [{"finish_reason": "stop", "message": {"content": "Done"}}], "usage": {"total_tokens": 100, "cost": .001}}, "INVALID_MODEL_ACTION"),
    (response({}, finish_reason="length"), "MODEL_OUTPUT_TRUNCATED"),
])
def test_invalid_response_repaired_with_durable_usage(lab, bad, expected):
    good = draft({"action": "REQUEST_REVIEW", "reason": "Need independent review"})
    pipeline, run, controller, bodies = controller_for(lab, [bad, response(good.model_dump())])
    try:
        actual, call_id = controller.decide(run)
        assert actual == good
        calls = pipeline.state.rows("SELECT * FROM model_calls ORDER BY created_at")
        assert [c["status"] for c in calls] == ["REJECTED", "RESPONDED"]
        saved = pipeline.artifacts.load(calls[0]["response_uri"])
        assert saved["diagnostic"]["error_code"] == expected
        assert "PRIVATE_REASONING" not in canonical(saved).decode()
        assert "response_validation_feedback" in bodies[1]["messages"][-1]["content"]
        assert Budget(pipeline.state, run).snapshot()["tokens"] == 200
        assert Budget(pipeline.state, run).snapshot()["cost_usd"] == pytest.approx(.002)
        assert Budget(pipeline.state, run).snapshot()["decisions"] == 2
        assert not pipeline.state.rows("SELECT * FROM acquisition_actions")
        assert controller.decide(run)[1] == call_id
        assert len(bodies) == 2
    finally:
        controller.close()


def test_repair_limit_survives_controller_restart(lab):
    bad = response({})
    pipeline, run, controller, bodies = controller_for(lab, [bad] * 3)
    try:
        result = run_agent(pipeline, run, controller=controller)
        assert result["status"] == "REVIEW_REQUIRED"
        outcome = json.loads(result["result"])
        assert outcome["controller_available"] is True
        assert outcome["error_details"]["rejected_responses"] == 3
        assert outcome["error_details"]["last_failure"]["error_code"] == "MODEL_SCHEMA_INVALID"
        assert not pipeline.state.rows("SELECT * FROM acquisition_actions")
        before = Budget(pipeline.state, run).snapshot()
        other = OpenRouterController(pipeline, client=controller.client, api_key="sk-or-v1-secret")
        with pytest.raises(AcquisitionError, match="INVALID_MODEL_ACTION"):
            other.decide(run)
        assert len(bodies) == 3
        assert Budget(pipeline.state, run).snapshot() == before
    finally:
        controller.close()


def test_received_response_recovered_after_local_interruption(lab, monkeypatch):
    good = draft({"action": "REQUEST_REVIEW", "reason": "Review"})
    pipeline, run, controller, bodies = controller_for(lab, [response(good.model_dump())])
    original = controller.decode_received
    def crash(call):
        raise RuntimeError("local interruption after response persisted")
    monkeypatch.setattr(controller, "decode_received", crash)
    try:
        with pytest.raises(RuntimeError, match="local interruption"):
            controller.decide(run)
        assert pipeline.state.one("SELECT status FROM model_calls")["status"] == "RECEIVED"
        before = Budget(pipeline.state, run).snapshot()
        monkeypatch.setattr(controller, "decode_received", original)
        assert controller.decide(run)[0] == good
        assert len(bodies) == 1
        assert Budget(pipeline.state, run).snapshot() == before
    finally:
        controller.close()


def test_native_tool_feedback_and_plain_text_completion_repair(lab):
    env = lab[0]
    sequence = [response(draft({"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"}).model_dump()),
                response(draft({"action": "RUN_BATCH", "max_documents": 10}).model_dump()),
                {"choices": [{"message": {"content": "Completed"}, "finish_reason": "stop"}], "usage": {"total_tokens": 100, "cost": .001}},
                response(draft({"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}).model_dump())]
    pipeline, run, controller, bodies = controller_for(lab, sequence)
    try:
        assert run_agent(pipeline, run, controller=controller)["status"] == "COMPLETED_SCOPE"
        assert len(bodies) == 4
        history = bodies[1]["messages"]
        assistant = next(m for m in history if m["role"] == "assistant")
        tool = next(m for m in history if m["role"] == "tool")
        assert tool["tool_call_id"] == assistant["tool_calls"][0]["id"] == "native-tool-id"
        assert json.loads(tool["content"])["measured_changes"]["new_urls"] == 1
        assert len(pipeline.state.rows("SELECT * FROM acquisition_actions")) == 3
        assert len(pipeline.state.rows("SELECT * FROM document_versions")) == 1
        assert Budget(pipeline.state, run).snapshot()["tokens"] == 400
    finally:
        controller.close()


def test_native_tool_loop_inspects_discovered_article_then_acquires(lab):
    env = lab[0]
    actions = [
        {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"},
        {"action": "INSPECT_SOURCE", "url": env.base + "/vi/article"},
        {"action": "RUN_BATCH", "max_documents": 10},
        {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"},
    ]
    pipeline, run, controller, bodies = controller_for(lab, [response(draft(a).model_dump()) for a in actions])
    try:
        assert run_agent(pipeline, run, controller=controller)["status"] == "COMPLETED_SCOPE"
        assert len(bodies) == 4
        observations = [json.loads(r["observation"]) for r in pipeline.state.rows("SELECT observation FROM acquisition_actions ORDER BY created_at")]
        assert all(o["result_code"] == "OK" for o in observations)
        assert observations[2]["measured_changes"]["accepted"] == 1
    finally:
        controller.close()


@pytest.mark.parametrize("http_status,code", [(401, "401"), (200, 402), (429, 429)])
def test_provider_errors_not_retried_and_redacted(lab, http_status, code):
    failure = httpx.Response(http_status, json={"error": {"code": code, "message": "Denied sk-or-v1-secret", "metadata": {"raw": "PRIVATE"}}, "usage": {"total_tokens": 25, "cost": .0001}})
    pipeline, run, controller, bodies = controller_for(lab, [failure])
    try:
        with pytest.raises(AcquisitionError, match={401: "AUTH_FAILED", 200: "CREDITS_EXHAUSTED", 429: "RATE_LIMITED"}[http_status]):
            controller.decide(run)
        row = pipeline.state.one("SELECT * FROM model_calls")
        assert row["status"] == "PROVIDER_ERROR"
        data = pipeline.artifacts.read(row["response_uri"]).decode()
        assert "sk-or-v1-secret" not in data and "PRIVATE" not in data
        assert "[REDACTED]" in data
        with pytest.raises(AcquisitionError):
            controller.decide(run)
        assert len(bodies) == 1
        assert Budget(pipeline.state, run).snapshot()["tokens"] == 25
    finally:
        controller.close()


def test_mandatory_reasoning_not_silently_disabled(lab):
    pipeline, run, controller, bodies = controller_for(lab, [])
    controller.client.close()
    controller.client = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"id": "test/model", "supported_parameters": ["tools", "reasoning"], "reasoning": {"mandatory": True}}]})))
    try:
        with pytest.raises(AcquisitionError, match="MODEL_REASONING_REQUIRED"):
            controller.decide(run)
        assert not bodies and not pipeline.state.rows("SELECT * FROM model_calls")
    finally:
        controller.close()


def test_repair_cannot_bypass_decision_budget(lab):
    pipeline, run, controller, bodies = controller_for(lab, [response({})])
    # Lock a stricter budget into the run snapshot, as a source policy could do.
    saved = json.loads(pipeline.run(run)["config"])
    saved["effective_limits"]["max_decisions"] = 1
    pipeline.state.db.execute("UPDATE ingestion_runs SET config=? WHERE run_id=?", (canonical(saved).decode(), run))
    try:
        result = run_agent(pipeline, run, controller=controller)
        assert result["status"] == "BUDGET_EXHAUSTED"
        assert json.loads(result["result"])["error_details"]["limit"] == "decisions"
        assert len(bodies) == 1
        assert not pipeline.state.rows("SELECT * FROM acquisition_actions")
    finally:
        controller.close()


def test_missing_usage_retains_conservative_reservation(lab):
    good = response(draft({"action": "REQUEST_REVIEW", "reason": "Review"}).model_dump())
    good.pop("usage")
    pipeline, run, controller, bodies = controller_for(lab, [good])
    try:
        controller.decide(run)
        call = pipeline.state.one("SELECT * FROM model_calls")
        used = Budget(pipeline.state, run).snapshot()
        assert used["tokens"] == call["reserved_tokens"]
        assert used["cost_usd"] == call["reserved_cost"]
        assert json.loads(call["usage"])["accounting"] == {"tokens_reported": False, "cost_reported": False}
    finally:
        controller.close()
