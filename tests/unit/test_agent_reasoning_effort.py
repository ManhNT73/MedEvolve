"""reasoning_effort on the Module 3/4/5 agent endpoints: sent when set, absent from dumps/hashes when not."""
import json

import httpx

from medevolve.alignment.config import AlignmentPolicyConfig, load_alignment_config
from medevolve.enrichment.config import EnrichmentPolicyConfig, load_policy_config
from medevolve.llm import OpenRouterChatClient
from medevolve.validation.config import ValidationPolicyConfig, load_validation_config


def test_reasoning_effort_is_dumped_only_when_set():
    alignment = load_alignment_config("configs/alignment_policy.9router.yaml")
    enrichment = load_policy_config("configs/enrichment_policy.agent.yaml")
    validation = load_validation_config("configs/validation_policy.agent.yaml")
    assert "reasoning_effort" not in alignment.model_dump()["adjudication"]["agent"]
    assert "reasoning_effort" not in enrichment.model_dump()["agent"]
    assert "reasoning_effort" not in validation.model_dump()["judge"]

    data = alignment.model_dump(mode="json")
    data["adjudication"]["agent"]["reasoning_effort"] = "low"
    assert AlignmentPolicyConfig.model_validate(data).model_dump()["adjudication"]["agent"]["reasoning_effort"] == "low"
    data = enrichment.model_dump(mode="json")
    data["agent"]["reasoning_effort"] = "low"
    assert EnrichmentPolicyConfig.model_validate(data).agent.reasoning_effort == "low"
    data = validation.model_dump(mode="json")
    data["judge"]["reasoning_effort"] = "low"
    assert ValidationPolicyConfig.model_validate(data).judge.reasoning_effort == "low"


def test_chat_client_sends_reasoning_effort_only_when_configured():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "{}"}}], "usage": {}})

    for effort in (None, "low"):
        client = OpenRouterChatClient(api_key="k", base_url="http://router.test/v1", reasoning_effort=effort,
                                      client=httpx.Client(base_url="http://router.test/v1", transport=httpx.MockTransport(handler)))
        client.complete(model="m", messages=[{"role": "user", "content": "x"}], temperature=0, max_tokens=10)
    assert "reasoning_effort" not in seen[0] and seen[1]["reasoning_effort"] == "low"
