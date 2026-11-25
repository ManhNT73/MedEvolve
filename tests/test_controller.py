import json

import httpx
import pytest

from medevolve.ingestion.controller import OpenRouterController, run_agent
from medevolve.ingestion.models import ControllerDraft, LLMConfig, canonical
from medevolve.ingestion.network import AcquisitionError, Budget


class ObservingModel:
    """Scripted model double: verifies runtime feedback, not LLM intelligence."""
    def __init__(self, pipeline, actions):
        self.pipeline, self.actions = pipeline, iter(actions)
        self.observations = []

    def decide(self, run_id):
        state = self.pipeline.observe(run_id)
        self.observations.append(state)
        action = next(self.actions)
        Budget(self.pipeline.state, run_id).reserve(decisions=1)
        return ControllerDraft(action=action, reason_code="FIXTURE_MODEL", decision_summary="Scripted model double for integration test only", expected_postcondition="Tool result", objective="Collect fixture articles", discovery_channels=["rss"], completion_checks=["discovery and frontier complete"]), "stub_call_" + str(len(self.observations))


def test_m1_at_13_observe_decide_tool_feedback(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    model = ObservingModel(pipeline, [
        {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"},
        {"action": "RUN_BATCH", "max_documents": 10},
        {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"},
    ])
    result = run_agent(pipeline, run, controller=model)
    assert result["status"] == "COMPLETED_SCOPE"
    assert not model.observations[0]["due_frontier"]
    assert model.observations[1]["due_frontier"]
    assert model.observations[2]["recent_observations"][0]["measured_changes"]["accepted"] == 1
    assert len(pipeline.state.rows("SELECT * FROM acquisition_plans")) == 3


def test_m1_at_16_no_progress_and_false_completion(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    model = ObservingModel(pipeline, [{"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}] * 3)
    assert run_agent(pipeline, run, controller=model)["status"] == "NO_PROGRESS"
    assert all(json.loads(r["observation"])["result_code"] == "FALSE_COMPLETION" for r in pipeline.state.rows("SELECT observation FROM acquisition_actions"))


@pytest.mark.parametrize("choice,send_parallel", [("function", True), ("auto", False)])
def test_openrouter_native_tools_budget_response_recovery(lab, choice, send_parallel):
    env, pipeline, source, _ = lab
    pipeline.experiment.limits.max_cost_usd = 1
    pipeline.experiment.llm = LLMConfig(model="test/model", provider="test-provider", max_cost_usd=1, input_price_per_million=1, output_price_per_million=2, tool_choice_mode=choice, send_parallel_tool_calls=send_parallel)
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    calls = []
    draft = ControllerDraft(action={"action": "REQUEST_REVIEW", "reason": "Example"}, reason_code="TEST", decision_summary="Test response", expected_postcondition="review queued", objective="Fixture acquisition", discovery_channels=["rss"], completion_checks=["frontier empty"])
    def handle(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test/model", "supported_parameters": ["tools"]}]})
        body = json.loads(request.content)
        assert body["provider"]["allow_fallbacks"] is False
        if send_parallel:
            assert body["parallel_tool_calls"] is False
        else:
            assert "parallel_tool_calls" not in body
        assert body["tool_choice"] == ({"type": "function", "function": {"name": "take_action"}} if choice == "function" else choice)
        assert request.headers["Authorization"] == "Bearer fake-key"
        return httpx.Response(200, json={"id": "generation-fixture", "choices": [{"message": {"tool_calls": [{"function": {"name": "take_action", "arguments": canonical(draft.model_dump()).decode()}}]}}], "usage": {"total_tokens": 250, "cost": 0.001}})
    client = httpx.Client(base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(handle))
    controller = OpenRouterController(pipeline, client=client, api_key="fake-key")
    first, first_id = controller.decide(run)
    recovered, recovered_id = controller.decide(run)
    assert first == recovered and first_id == recovered_id
    assert len(calls) == 2  # preflight + one generation, no generation on recovery
    assert Budget(pipeline.state, run).snapshot()["tokens"] == 250
    assert "fake-key" not in pipeline.state.one("SELECT config FROM ingestion_runs")["config"]
    controller.close()


def test_model_unknown_remote_outcome_retains_budget(lab):
    env, pipeline, source, _ = lab
    pipeline.experiment.limits.max_cost_usd = 1
    pipeline.experiment.llm = LLMConfig(model="test/model", provider="test", max_cost_usd=1, input_price_per_million=1, output_price_per_million=1)
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test/model", "supported_parameters": ["tools"]}]})
        raise httpx.ReadTimeout("response lost")
    controller = OpenRouterController(pipeline, client=httpx.Client(base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(handle)), api_key="fake")
    with pytest.raises(AcquisitionError, match="CONTROLLER_UNAVAILABLE"):
        controller.decide(run)
    budget = Budget(pipeline.state, run).snapshot()
    assert budget["tokens"] > 0 and budget["cost_usd"] > 0
    with pytest.raises(AcquisitionError, match="MODEL_CALL_UNCERTAIN"):
        controller.decide(run)
    assert Budget(pipeline.state, run).snapshot() == budget
    controller.close()


def test_all_ten_actions_present_in_schema():
    from medevolve.ingestion.models import AcquisitionDecision
    variants = AcquisitionDecision.model_json_schema()["$defs"]
    actions = {value["properties"]["action"]["const"] for value in variants.values() if "action" in value.get("properties", {})}
    assert actions == {"INSPECT_SOURCE", "DISCOVER_URLS", "RUN_BATCH", "RENDER_SAMPLE", "PROPOSE_ADAPTER", "TEST_ADAPTER", "ACTIVATE_ADAPTER", "REPRIORITIZE", "REQUEST_REVIEW", "STOP_RUN"}


def test_m1_at_13_14_template_repair_tool_roundtrip(lab):
    env, pipeline, source, adapter = lab
    env.drift = True
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    active = pipeline.run(run)["adapter_id"]
    class RepairModel:
        index = 0
        candidate = None
        def decide(self, run_id):
            observed = pipeline.observe(run_id)
            latest = observed["recent_observations"][0] if observed["recent_observations"] else {}
            if self.index == 0:
                action = {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"}
            elif self.index == 1:
                action = {"action": "RUN_BATCH", "max_documents": 10}
            elif self.index == 2:
                action = {"action": "INSPECT_SOURCE", "artifact_uri": latest["artifact_refs"][0]}
            elif self.index == 3:
                action = {"action": "PROPOSE_ADAPTER", "base_version": active, "patch": {"body_selector": "article, .new-body"}}
            elif self.index == 4:
                self.candidate = latest["measured_changes"]["candidate_id"]
                action = {"action": "TEST_ADAPTER", "candidate_id": self.candidate, "fixture_set_id": source.source_id + "__article"}
            elif self.index == 5:
                action = {"action": "ACTIVATE_ADAPTER", "candidate_id": self.candidate, "report_id": latest["measured_changes"]["report_id"], "expected_active_version": active}
            elif self.index == 6:
                action = {"action": "RUN_BATCH", "max_documents": 10}
            else:
                action = {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}
            self.index += 1
            Budget(pipeline.state, run_id).reserve(decisions=1)
            return ControllerDraft(action=action, reason_code="SCRIPTED_REPAIR", decision_summary="Integration model double only", expected_postcondition="Measured repair state", objective="Recover synthetic template", discovery_channels=["rss"], completion_checks=["valid documents", "no open reviews"]), "repair_call_" + str(self.index)
    result = run_agent(pipeline, run, controller=RepairModel())
    assert result["status"] == "COMPLETED_SCOPE"
    assert len(pipeline.state.rows("SELECT * FROM document_versions")) == 1
    assert not pipeline.state.rows("SELECT * FROM acquisition_review_tasks WHERE status='OPEN'")
    assert pipeline.run(run)["adapter_id"] != active


def test_b1_fixed_plan_uses_one_model_call(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id, variant="ACQ-B1")
    class OneShotModel:
        calls = 0
        def decide(self, run_id):
            self.calls += 1
            actions = [{"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"}, {"action": "RUN_BATCH", "max_documents": 10}, {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}]
            return ControllerDraft(action=actions[0], initial_actions=actions, reason_code="FIXED", decision_summary="Fixed plan model double", expected_postcondition="Scope completed", objective="Fixture", discovery_channels=["rss"], completion_checks=["frontier empty"]), "fixed_model_call"
    model = OneShotModel()
    assert run_agent(pipeline, run, controller=model)["status"] == "COMPLETED_SCOPE"
    assert model.calls == 1


def test_document_quota_stops_the_run_and_leaves_due_urls_for_later(lab):
    """limits.max_new_versions: the run ends as BUDGET_EXHAUSTED (DOCUMENT_QUOTA_REACHED) once it has created
    that many versions while due URLs remain; the rest stay PENDING in the frontier."""
    env, pipeline, source, _ = lab
    source.policy.limits.max_new_versions = 1
    pipeline.register(source)
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    model = ObservingModel(pipeline, [
        {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"},
        {"action": "RUN_BATCH", "max_documents": 10},
    ])
    model_decide = model.decide

    def decide(run_id):  # after discovery, a second due URL ranked below the real article
        if len(model.observations) == 1:
            now = pipeline.clock()
            pipeline.state.db.execute(
                "INSERT INTO url_frontier(frontier_id,source_id,normalized_url,url_role,discovery_method,first_seen_at,"
                "last_seen_at,next_fetch_at,priority) VALUES('url_extra',?,?, 'ARTICLE','rss',?,?,?,-1)",
                (source.source_id, env.base + "/vi/article?extra=1", now, now, now))
        return model_decide(run_id)

    model.decide = decide
    result = run_agent(pipeline, run, controller=model)
    assert result["status"] == "BUDGET_EXHAUSTED"
    batch = json.loads(pipeline.state.rows("SELECT observation FROM acquisition_actions ORDER BY created_at")[-1]["observation"])
    assert batch["measured_changes"]["error_code"] == "DOCUMENT_QUOTA_REACHED"
    assert [o["result_code"] for o in batch["measured_changes"]["outcomes"]] == ["VERSION_CREATED"]
    assert pipeline.state.one("SELECT status FROM url_frontier WHERE frontier_id='url_extra'")["status"] == "PENDING"


def test_document_quota_without_due_urls_lets_the_run_complete(lab):
    env, pipeline, source, _ = lab
    source.policy.limits.max_new_versions = 1
    pipeline.register(source)
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    model = ObservingModel(pipeline, [
        {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"},
        {"action": "RUN_BATCH", "max_documents": 10},
        {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"},
    ])
    assert run_agent(pipeline, run, controller=model)["status"] == "COMPLETED_SCOPE"


def test_controller_on_a_router_endpoint(lab, monkeypatch):
    """base_url_env/api_key_env: OpenAI-compatible router; OpenRouter-only fields are not sent."""
    env, pipeline, source, _ = lab
    monkeypatch.setenv("ROUTER_KEY", "router-key")
    pipeline.experiment.limits.max_cost_usd = 1
    pipeline.experiment.llm = LLMConfig(model="bio", provider="9router", base_url_env="ROUTER_URL", api_key_env="ROUTER_KEY",
                                        max_cost_usd=1, input_price_per_million=1, output_price_per_million=2,
                                        tool_choice_mode="auto", send_parallel_tool_calls=False)
    run = pipeline.create_run(source.source_id, variant="ACQ-Full")
    draft = ControllerDraft(action={"action": "REQUEST_REVIEW", "reason": "Example"}, reason_code="TEST", decision_summary="Test response", expected_postcondition="review queued", objective="Fixture acquisition", discovery_channels=["rss"], completion_checks=["frontier empty"])

    def handle(request):
        assert request.headers["Authorization"] == "Bearer router-key"
        if request.method == "GET":  # a router lists model ids without supported_parameters
            return httpx.Response(200, json={"data": [{"id": "bio"}]})
        body = json.loads(request.content)
        assert "provider" not in body and "usage" not in body and body["stream"] is False
        tools = json.dumps(body["tools"])
        assert "discriminator" not in tools and "\"const\"" not in tools and "$ref" not in tools
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{"function": {"name": "take_action", "arguments": canonical(draft.model_dump()).decode()}}]}}], "usage": {"total_tokens": 100}})

    controller = OpenRouterController(pipeline, client=httpx.Client(base_url="http://router.test/v1", transport=httpx.MockTransport(handle)))
    assert controller.custom_endpoint
    assert controller.decide(run)[0] == draft
    controller.close()


def test_controller_on_a_router_refuses_an_unlisted_model(lab, monkeypatch):
    env, pipeline, source, _ = lab
    monkeypatch.setenv("ROUTER_KEY", "router-key")
    pipeline.experiment.llm = LLMConfig(model="bio", provider="9router", base_url="http://router.test/v1", api_key_env="ROUTER_KEY",
                                        max_cost_usd=1, input_price_per_million=1, output_price_per_million=2)
    client = httpx.Client(base_url="http://router.test/v1", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"id": "other"}]})))
    controller = OpenRouterController(pipeline, client=client)
    with pytest.raises(AcquisitionError) as exc:
        controller.preflight()
    assert exc.value.code == "MODEL_NOT_AVAILABLE"
    controller.close()


def test_baseline_stops_at_the_document_quota(lab):
    env, pipeline, source, _ = lab
    source.policy.limits.max_new_versions = 1
    pipeline.register(source)
    run = pipeline.create_run(source.source_id, variant="ACQ-B0")
    pipeline.state.db.execute(  # a second due URL ranked below the fixture article
        "INSERT INTO url_frontier(frontier_id,source_id,normalized_url,url_role,discovery_method,first_seen_at,"
        "last_seen_at,next_fetch_at,priority) VALUES('url_extra',?,?,'ARTICLE','rss','0','0','0',-1)",
        (source.source_id, env.base + "/vi/article?extra=1"))
    result = pipeline.baseline(run)
    assert result["status"] == "BUDGET_EXHAUSTED"
    assert json.loads(result["result"])["error_code"] == "DOCUMENT_QUOTA_REACHED"
    assert pipeline.state.one("SELECT status FROM url_frontier WHERE frontier_id='url_extra'")["status"] == "PENDING"
