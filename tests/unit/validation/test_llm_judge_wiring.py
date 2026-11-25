"""Module 5 as an agent: the LLM judge policy, its endpoint (9router like Module 3/4) and its wiring into
the cycles (paper setup). No real model call: the chat client is scripted."""

import json
from pathlib import Path

import pytest
from builders import FakeChat, judge_reply

from medevolve.domain.enums import JudgeVerdict, UpdateAction
from medevolve.evaluation import Variant, run_experiment
from medevolve.llm import CacheOnlyChatClient, InMemoryResponseCache, OpenRouterChatClient
from medevolve.orchestration import approve_all
from medevolve.orchestration.stream import load_stream
from medevolve.validation import (
    JudgeConfig,
    LexicalGroundingJudge,
    LLMSemanticJudge,
    ValidationPolicyConfig,
    build_judge,
    load_validation_config,
)

ROOT = Path(__file__).resolve().parents[3]
AGENT_POLICY = ROOT / "configs" / "validation_policy.agent.yaml"
BASELINE_POLICY = ROOT / "configs" / "validation_policy.yaml"
STREAM = ROOT / "tests" / "fixtures" / "cycles" / "stream_demo.json"
KG = json.loads((ROOT / "tests" / "fixtures" / "enrichment" / "kg_snapshot.json").read_text(encoding="utf-8"))


def test_agent_policy_differs_from_the_baseline_only_in_the_judge_and_its_version():
    agent, baseline = load_validation_config(AGENT_POLICY), load_validation_config(BASELINE_POLICY)
    assert agent.judge.kind == "llm" and agent.judge.model and agent.judge.api_key_env == "NINEROUTER_KEY"
    assert baseline.judge.kind == "lexical"
    a, b = agent.model_dump(mode="json"), baseline.model_dump(mode="json")
    assert {k for k in a if a[k] != b[k]} == {"judge", "policy_name", "policy_version"}
    assert agent.config_hash() != baseline.config_hash()


def test_a_config_without_endpoint_dumps_as_before_the_endpoint_fields_existed():
    dumped = JudgeConfig().model_dump(mode="json")
    assert not {"base_url", "base_url_env", "api_key_env"} & set(dumped)
    assert JudgeConfig.model_validate(dumped) == JudgeConfig()
    with pytest.raises(ValueError):
        JudgeConfig(kind="llm", model="m", base_url="http://x/v1", base_url_env="ROUTER_URL")


def test_endpoint_is_part_of_the_identity_only_when_not_openrouter():
    plain = LLMSemanticJudge(FakeChat("{}"), JudgeConfig(kind="llm", model="m"))
    routed = LLMSemanticJudge(FakeChat("{}"), JudgeConfig(kind="llm", model="m", base_url="http://localhost:20128/v1"))
    assert "base_url" not in plain.identity()
    assert routed.identity()["base_url"] == "http://localhost:20128/v1"


def test_build_judge_uses_the_configured_endpoint_and_key(monkeypatch):
    monkeypatch.setenv("NINEROUTER_KEY", "k-test")
    judge = build_judge(load_validation_config(AGENT_POLICY).judge)
    assert isinstance(judge, LLMSemanticJudge) and isinstance(judge.client, OpenRouterChatClient)
    assert str(judge.client.client.base_url).rstrip("/") == "http://localhost:20128/v1"
    monkeypatch.delenv("NINEROUTER_KEY")
    with pytest.raises(RuntimeError, match="NINEROUTER_KEY"):
        build_judge(load_validation_config(AGENT_POLICY).judge)
    assert isinstance(build_judge(load_validation_config(BASELINE_POLICY).judge), LexicalGroundingJudge)


def _run(judge):
    base = load_validation_config(AGENT_POLICY)
    config = ValidationPolicyConfig.model_validate(
        {**base.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": ["TIER_DEMO_TRUSTED"]})
    return run_experiment(load_stream(STREAM), KG, Variant.FULL, validation_config=config, review=approve_all,
                          judge=judge)


def _judged(run):
    return [r for r in run.runner.validations.all()
            if r.judge is not None and r.action in (UpdateAction.ENRICH_DESCRIPTION, UpdateAction.ENRICH_CLAIM)]


def test_cycles_run_module5_with_the_llm_judge_and_replay_from_its_cache():
    config = load_validation_config(AGENT_POLICY).judge
    chat, cache = FakeChat(judge_reply("SUPPORTS")), InMemoryResponseCache()
    first = _run(LLMSemanticJudge(chat, config, cache))
    judged = _judged(first)
    assert chat.calls and judged
    assert {r.judge.judge_name for r in judged} == {"llm-judge"}
    assert all(r.judge.verdict is JudgeVerdict.SUPPORTS and r.judge.cited_evidence_ids for r in judged)

    # Same inputs, cache only: no model call, same verdicts.
    offline = CacheOnlyChatClient()
    second = _judged(_run(LLMSemanticJudge(offline, config, cache)))
    assert offline.misses == 0
    assert [r.judge.verdict for r in second] == [r.judge.verdict for r in judged]


def test_a_judge_without_answers_never_counts_as_support():
    offline = CacheOnlyChatClient()
    judged = _judged(_run(LLMSemanticJudge(offline, load_validation_config(AGENT_POLICY).judge, InMemoryResponseCache())))
    assert offline.misses and judged
    assert {r.judge.verdict for r in judged} == {JudgeVerdict.ERROR}
    assert all(r.decision.value != "ACCEPTED" for r in judged)
