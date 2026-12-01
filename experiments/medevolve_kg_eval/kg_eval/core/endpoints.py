"""Judge endpoints, the base config of every evaluation, and the plain-text chat client the judges use."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.llm import CappedChatClient, ChatCompletion, OpenRouterChatClient, _completion_json, chat_client_for

HUMAN = "human"  # rater name reserved for the human labels


class JudgeEndpoint(BaseModel):
    """One LLM: an OpenAI-compatible endpoint (fields read by `medevolve.llm.chat_client_for`). The key comes
    from the env var `api_key_env`, the URL from `base_url` or the env var `base_url_env`."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    model: str = Field(min_length=1)
    provider: str | None = None
    base_url: str | None = None
    base_url_env: str | None = None
    api_key_env: str = Field(min_length=1)
    reasoning_effort: str | None = None
    enable_thinking: bool | None = None
    temperature: float = 0.0
    max_output_tokens: int = Field(default=8192, ge=256)
    request_timeout_seconds: float = Field(default=180, gt=0)

    def identity(self) -> dict[str, Any]:
        """What changes an answer: part of every cache key (the key value itself never is).
        `max_output_tokens` is not: it only decides whether an answer is cut off, and a cut-off answer is
        malformed and never cached, so raising it re-asks only the calls that were cut off."""
        return {
            "model": self.model, "provider": self.provider, "base_url": self.base_url,
            "base_url_env": self.base_url_env, "reasoning_effort": self.reasoning_effort,
            "enable_thinking": self.enable_thinking, "temperature": self.temperature,
        }


class EvalConfig(BaseModel):
    """Fields every evaluation config has. Bump `eval_version` on any change that can change a result."""

    model_config = ConfigDict(extra="forbid")

    eval_version: str = Field(min_length=1)
    seed: str = Field(min_length=1)
    judges: list[JudgeEndpoint] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_judges(self):
        names = [j.name for j in self.judges]
        if len(set(names)) != len(names):
            raise ValueError("judge names must be unique")
        if HUMAN in names:
            raise ValueError(f"judge name {HUMAN!r} is reserved for the human rater")
        return self


C = TypeVar("C", bound=BaseModel)


def load_config(cls: type[C], path: str | Path) -> C:
    return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def model_family(model: str) -> str:
    """Leading letters of the model id: deepseek-v4.1-flash -> deepseek, qwen3.8-flash -> qwen, glm-5.3 -> glm."""
    match = re.match(r"[a-z]+", model.lower())
    return match.group(0) if match else model.lower()


def check_judges_independent(judges: Iterable[JudgeEndpoint], pipeline_models: Iterable[str]) -> None:
    """MedKGent's judges are not the model that produced what they score. Refuse a judge of a pipeline model's
    family. A router alias (a name that is not a model id) cannot be checked here: reports keep the
    model_version it returns."""
    families = {model_family(m): m for m in pipeline_models}
    for judge in judges:
        if model_family(judge.model) in families:
            raise ValueError(f"judge {judge.name!r} ({judge.model}) is of a pipeline model's family "
                             f"({families[model_family(judge.model)]})")


class TextChatClient(OpenRouterChatClient):
    """`OpenRouterChatClient` without `response_format`: the judges answer in plain text, not JSON."""

    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature,
                                "max_tokens": max_tokens, "stream": False}
        if self.provider:
            body["provider"] = {"order": [self.provider], "allow_fallbacks": False, "require_parameters": True}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        if self.enable_thinking is not None:
            body["enable_thinking"] = self.enable_thinking
        response = self.client.post("/chat/completions", json=body, headers={"Authorization": "Bearer " + self.api_key})
        response.raise_for_status()
        data = _completion_json(response)
        usage = {k: int(v) for k, v in (data.get("usage") or {}).items() if isinstance(v, int)}
        return ChatCompletion(text=data["choices"][0]["message"]["content"] or "", model_version=data.get("model"),
                              usage=usage)


def text_client_for(endpoint: JudgeEndpoint) -> TextChatClient:
    """Like `chat_client_for` (same key, URL and options), but the client sends no `response_format`."""
    base = chat_client_for(endpoint)
    client = TextChatClient.__new__(TextChatClient)
    client.__dict__.update(base.__dict__)
    return client


def capped_client(endpoint: JudgeEndpoint, *, max_requests: int, ledger: Path) -> CappedChatClient:
    """Text client behind the request cap; the count lives in `ledger`, shared by every step of a run."""
    return CappedChatClient(text_client_for(endpoint), max_requests=max_requests, ledger_path=ledger)


def load_dotenv(*paths: Path) -> None:
    """Sets the variables of each .env file that are not already set (first file wins). Values are never printed."""
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))
