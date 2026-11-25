"""Module 2 through a self-hosted OpenAI-compatible router (9router profile); HTTP is mocked."""

import json

import httpx
import pytest

from medevolve.extraction.backends.openai_compatible import OpenAICompatibleBackend
from medevolve.extraction.config import load_profile
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.models import SupportCheck

PROFILE = "configs/extraction/medical-vi-zh-9router.yaml"


def _backend(handler):
    return OpenAICompatibleBackend(load_profile(PROFILE), client=httpx.Client(base_url="http://router/v1", transport=httpx.MockTransport(handler)), api_key="router-secret")


def test_router_profile_keeps_openrouter_profile_hash_stable():
    router, default = load_profile(PROFILE), load_profile()
    assert router.config.backend.endpoint.api_key_env == "NINEROUTER_KEY"
    assert default.config.backend.endpoint is None and "endpoint" not in default.snapshot["config"]["backend"]


def test_doctor_is_read_only_and_needs_the_model_listed():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"data": [{"id": "IR-benchmark"}]})

    backend = _backend(handler)
    report = backend.doctor()
    assert report["ready"] and seen == [("GET", "/v1/models")] and backend.endpoint["context_length"] == 128000
    assert "router-secret" not in json.dumps(report)
    missing = _backend(lambda r: httpx.Response(200, json={"data": [{"id": "other"}]})).doctor()
    assert missing["errors"] == ["MODEL_NOT_SERVED"]


def test_body_states_the_schema_and_decode_accepts_a_fenced_answer_upstream_name_recorded():
    answer = {"schema_version": "1.0", "unit_id": "unit_x", "coverage_complete": True, "empty_supported": False, "verdicts": [], "uncertainty_notes": []}
    schema = SupportCheck.model_json_schema()
    backend = _backend(lambda r: httpx.Response(200, json={"data": [{"id": "IR-benchmark"}]}))
    body = backend.body([{"role": "user", "content": "q"}], schema, "support_check")
    assert "provider" not in body and "reasoning" not in body and body["stream"] is False
    assert body["response_format"]["json_schema"]["name"] == "support_check"
    assert body["messages"][-1]["role"] == "system" and "support_check" in body["messages"][-1]["content"]

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "IR-benchmark"}]})
        return httpx.Response(200, json={"model": "upstream-x", "choices": [{"finish_reason": "stop", "message": {"content": "```json\n" + json.dumps(answer) + "\n```"}}]})

    backend = _backend(handler)
    backend.doctor()
    response = backend.send(body)
    assert response["model"] == "upstream-x"  # the router's upstream, recorded, not required to be model_id
    assert backend.decode(response, SupportCheck).unit_id == "unit_x"
    wrong_keys = {**response, "content": "```json\n" + json.dumps({**answer, "surface": "x"}) + "\n```"}
    with pytest.raises(ExtractionError) as invalid:  # only the fence is removed; the schema check is unchanged
        backend.decode(wrong_keys, SupportCheck)
    assert invalid.value.code == "OUTPUT_SCHEMA_INVALID"


def test_streamed_body_is_joined():
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in [
        {"model": "upstream-x", "choices": [{"delta": {"content": "{\"a\""}}]},
        {"choices": [{"delta": {"content": ": 1}"}, "finish_reason": "stop"}]}]) + "data: [DONE]\n\n"
    backend = _backend(lambda r: httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}))
    response = backend.send({"model": "IR-benchmark", "messages": []})
    assert response["content"] == '{"a": 1}' and response["finish_reason"] == "stop" and response["model"] == "upstream-x"


def test_router_usage_without_price_gets_a_marked_estimate_so_the_reservation_is_released():
    def handler(request):
        return httpx.Response(200, json={"model": "upstream-x", "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100, "completion_tokens_details": {"reasoning_tokens": 900}},
                                         "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})

    usage = _backend(handler).send({"model": "IR-benchmark", "messages": []})["usage"]
    assert usage["total_tokens"] == 2000  # reasoning reported outside total_tokens is counted as output
    assert usage["cost_source"] == "ESTIMATED_FROM_PROFILE_NOMINAL_PRICES" and usage["cost"] == pytest.approx((1000 * 0.07 + 1000 * 0.281) / 1e6)


def test_worker_lease_outlives_the_longest_single_call():
    from medevolve.extraction.runtime import BaselineRuntime

    class Repo:
        state = artifacts = clock = None

    profile = load_profile(PROFILE)
    assert BaselineRuntime(Repo(), profile, None).execution.lease_seconds >= profile.config.backend.request_timeout_seconds + 60


def test_prompt_files_select_a_versioned_prompt_and_change_only_that_profile(tmp_path):
    from medevolve.extraction.config import ExtractionProfile

    from .support import router_profile

    path = router_profile(tmp_path, {"prompt_files": {"local_support_check.v1.txt": "local_support_check.v2.txt"}})
    default, bio = load_profile(), load_profile(path)
    assert "prompt_files" not in default.snapshot["config"]
    assert "MUST be false" in bio.prompts["local_support_check.v1.txt"] and "MUST be false" not in default.prompts["local_support_check.v1.txt"]
    assert bio.snapshot["prompt_hashes"]["local_support_check.v1.txt"] != default.snapshot["prompt_hashes"]["local_support_check.v1.txt"]
    with pytest.raises(ValueError):
        ExtractionProfile.model_validate({**bio.config.model_dump(), "prompt_files": {"direct.v1.txt": "../secrets.txt"}})


def test_base_url_from_env_keeps_the_address_out_of_profile_and_hash(monkeypatch, tmp_path):
    from medevolve.extraction.config import OpenAICompatibleEndpoint

    from .support import router_profile

    path = router_profile(tmp_path, {'backend': {'endpoint': {'base_url': None, 'base_url_env': 'BIO_ROUTER_BASE_URL', 'api_key_env': 'API_KEY_1'}}})
    bio = load_profile(path)
    endpoint = bio.config.backend.endpoint
    assert endpoint.base_url is None and endpoint.base_url_env == "BIO_ROUTER_BASE_URL"
    hashed = bio.snapshot["config"]["backend"]["endpoint"]
    assert hashed == {"base_url_env": "BIO_ROUTER_BASE_URL", "api_key_env": "API_KEY_1", "context_length": 128000}
    monkeypatch.setenv("BIO_ROUTER_BASE_URL", "http://10.0.0.1:20128/v1")
    assert endpoint.resolve_base_url() == "http://10.0.0.1:20128/v1"
    assert bio.profile_hash == load_profile(path).profile_hash
    monkeypatch.delenv("BIO_ROUTER_BASE_URL")
    with pytest.raises(ValueError, match="BIO_ROUTER_BASE_URL"):
        endpoint.resolve_base_url()
    # A literal base_url is hashed as before (no base_url_env key appears).
    assert "base_url_env" not in load_profile(PROFILE).snapshot["config"]["backend"]["endpoint"]
    for both_or_none in ({"base_url": "http://a", "base_url_env": "X"}, {}):
        with pytest.raises(ValueError, match="ENDPOINT_BASE_URL_AMBIGUOUS"):
            OpenAICompatibleEndpoint.model_validate({**both_or_none, "api_key_env": "K", "context_length": 1})
