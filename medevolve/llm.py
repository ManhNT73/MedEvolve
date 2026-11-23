"""Shared OpenAI-compatible chat client (OpenRouter, as Module 1) and response cache.

Used by the Module 5 judge and the Module 3 alignment agent. Kept deliberately small:
callers own prompts, output parsing, caching keys and budgets.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx


@dataclass(frozen=True)
class ChatCompletion:
    text: str
    model_version: str | None = None
    # Provider-reported token usage, e.g. {"prompt_tokens": 812, "completion_tokens": 95}.
    usage: dict[str, int] = field(default_factory=dict)


class ChatClient(Protocol):
    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion: ...


class OpenRouterChatClient:
    """Minimal OpenAI-compatible client (same endpoint/env var as the Module 1 controller)."""

    def __init__(
        self,
        *,
        provider: str | None = None,
        api_key: str | None = None,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_seconds: float = 60,
        client: httpx.Client | None = None,
    ):
        self.provider = provider
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        if not self.api_key:
            raise RuntimeError("OPENROUTER_API_KEY is required for LLM calls")
        self.client = client or httpx.Client(base_url=base_url, timeout=timeout_seconds, trust_env=False)

    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self.provider:
            body["provider"] = {"order": [self.provider], "allow_fallbacks": False, "require_parameters": True}
        response = self.client.post("/chat/completions", json=body, headers={"Authorization": "Bearer " + self.api_key})
        response.raise_for_status()
        data = response.json()
        usage = {k: int(v) for k, v in (data.get("usage") or {}).items() if isinstance(v, int)}
        return ChatCompletion(
            text=data["choices"][0]["message"]["content"] or "", model_version=data.get("model"), usage=usage
        )


class ResponseCache(Protocol):
    def get(self, key: str) -> str | None: ...

    def put(self, key: str, raw_output: str) -> None: ...


class InMemoryResponseCache:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._data)

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def put(self, key: str, raw_output: str) -> None:
        self._data[key] = raw_output


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def strip_json_fence(raw: str) -> str:
    """Remove a Markdown code fence some models wrap around JSON output."""
    return _FENCE.sub("", raw)
