"""V4 semantic validation: does the quoted evidence support the proposed content? (§8.2, §8.5)

Two judges share the `SemanticJudge` protocol:

* `LexicalGroundingJudge` — deterministic baseline. SUPPORTS only when the content
  appears verbatim (after NFKC/casefold/whitespace normalization) in the quotes;
  otherwise it ABSTAINS and a human decides. It never claims REFUTES.
* `LLMSemanticJudge` — LLM-as-a-judge over an OpenAI-compatible chat endpoint
  (OpenRouter, as Module 1). Mitigations from §8.5: a separate model/prompt from
  the extractor, the extractor's own decision (risk hint, flags, stances) is
  hidden, specific span citations are required and checked, model/version/
  prompt hash/raw + normalized output are logged, and results are cached by
  model + prompt + input hash. Source text is passed as JSON data and the prompt
  tells the model to ignore instructions inside it (prompt-injection defence).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from medevolve.domain.enums import JudgeVerdict, Language
from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.domain.normalization import normalize_surface
from medevolve.domain.validation import JudgeRecord
from medevolve.validation.config import JudgeConfig

PROMPT_DIR = Path(__file__).parent / "prompts"


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_span_id: str
    text: str


class JudgeRequest(BaseModel):
    """What the judge sees. Deliberately excludes Module 4's risk hint, flags and stances (§8.5)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_kind: Literal["DESCRIPTION", "CLAIM"]
    language: Language
    statement: dict[str, Any]
    evidence: list[EvidenceQuote] = Field(min_length=1)

    def input_hash(self) -> str:
        return stable_hash(self.model_dump(mode="json"))


class SemanticJudge(Protocol):
    name: str

    def identity(self) -> dict[str, Any]:
        """Stable description of the judge; part of the validation key."""
        ...

    def judge(self, request: JudgeRequest) -> JudgeRecord: ...


# ------------------------------------------------------------------ lexical

_TRAILING_PUNCT = re.compile(r"[\s.。!！?？;；:：,，、]+$")


def _norm(text: str) -> str:
    return _TRAILING_PUNCT.sub("", normalize_surface(text))


class LexicalGroundingJudge:
    """Deterministic baseline: verbatim support or abstain. Cannot verify claims."""

    name = "lexical-grounding"
    version = "lexical-grounding-v1"

    def identity(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version}

    def judge(self, request: JudgeRequest) -> JudgeRecord:
        base = dict(judge_name=self.name, model_version=self.version, input_hash=request.input_hash())
        if request.item_kind == "DESCRIPTION":
            needle = _norm(str(request.statement.get("description", "")))
            cited = [q.evidence_span_id for q in request.evidence if needle and needle in normalize_surface(q.text)]
            if not cited and needle and needle in normalize_surface(" ".join(q.text for q in request.evidence)):
                cited = [q.evidence_span_id for q in request.evidence]
            if cited:
                return JudgeRecord(**base, verdict=JudgeVerdict.SUPPORTS, cited_evidence_ids=cited)
            return JudgeRecord(**base, verdict=JudgeVerdict.ABSTAIN, error_code="NOT_VERBATIM")
        # A predicate between two concepts cannot be verified by string matching.
        return JudgeRecord(**base, verdict=JudgeVerdict.ABSTAIN, error_code="CLAIM_NEEDS_SEMANTIC_JUDGE")


# ---------------------------------------------------------------------- LLM


@dataclass(frozen=True)
class ChatCompletion:
    text: str
    model_version: str | None = None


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
            raise RuntimeError("OPENROUTER_API_KEY is required for the LLM judge")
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
        return ChatCompletion(text=data["choices"][0]["message"]["content"] or "", model_version=data.get("model"))


class JudgeCache(Protocol):
    def get(self, key: str) -> str | None: ...

    def put(self, key: str, raw_output: str) -> None: ...


class InMemoryJudgeCache:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._data)

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def put(self, key: str, raw_output: str) -> None:
        self._data[key] = raw_output


class _JudgeOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    verdict: Literal["SUPPORTS", "REFUTES", "INSUFFICIENT"]
    evidence_span_ids: list[str] = Field(default_factory=list)
    qualifiers_complete: bool | None = None
    missing_conditions: list[str] = Field(default_factory=list)
    note: str = ""


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def load_prompt(prompt_version: str) -> str:
    path = PROMPT_DIR / f"{prompt_version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown judge prompt_version {prompt_version!r}")
    return path.read_text(encoding="utf-8")


class LLMSemanticJudge:
    name = "llm-judge"

    def __init__(self, client: ChatClient, config: JudgeConfig, cache: JudgeCache | None = None):
        if config.kind != "llm" or not config.model:
            raise ValueError("LLMSemanticJudge needs judge.kind=llm and a model")
        self.client = client
        self.config = config
        self.cache = cache if cache is not None else InMemoryJudgeCache()
        self.prompt = load_prompt(config.prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)

    def identity(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "model": self.config.model,
            "provider": self.config.provider,
            "temperature": self.config.temperature,
            "prompt_version": self.config.prompt_version,
            "prompt_hash": self.prompt_hash,
        }

    def _messages(self, request: JudgeRequest) -> list[dict[str, str]]:
        task = {"DESCRIPTION": "DESCRIPTION_SUPPORT", "CLAIM": "CLAIM_SUPPORT"}[request.item_kind]
        payload = {
            "task": task,
            "language": request.language.value,
            "statement": request.statement,
            "evidence": [q.model_dump() for q in request.evidence],
        }
        return [
            {"role": "system", "content": self.prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
        ]

    def judge(self, request: JudgeRequest) -> JudgeRecord:
        input_hash = request.input_hash()
        meta = dict(
            judge_name=self.name,
            model_id=self.config.model,
            temperature=self.config.temperature,
            prompt_version=self.config.prompt_version,
            prompt_hash=self.prompt_hash,
            input_hash=input_hash,
        )
        cache_key = stable_hash({**self.identity(), "input_hash": input_hash})
        raw = self.cache.get(cache_key)
        cached = raw is not None
        model_version: str | None = None
        if raw is None:
            try:
                completion = self.client.complete(
                    model=str(self.config.model),
                    messages=self._messages(request),
                    temperature=self.config.temperature,
                    max_tokens=self.config.max_output_tokens,
                )
            except Exception as exc:  # provider down / HTTP error: never counts as support
                return JudgeRecord(**meta, verdict=JudgeVerdict.ERROR, error_code=f"JUDGE_UNAVAILABLE:{type(exc).__name__}")
            raw, model_version = completion.text, completion.model_version

        parsed, error = self._parse(raw, request)
        if parsed is None:
            return JudgeRecord(**meta, model_version=model_version, raw_output=raw, verdict=JudgeVerdict.ERROR,
                               error_code=error, cached=cached)
        if not cached:
            # Only well-formed answers are cached, so a malformed one is retried next time.
            self.cache.put(cache_key, raw)
        return JudgeRecord(
            **meta,
            model_version=model_version,
            raw_output=raw,
            verdict=JudgeVerdict(parsed.verdict),
            cited_evidence_ids=parsed.evidence_span_ids,
            qualifiers_complete=parsed.qualifiers_complete if request.item_kind == "CLAIM" else None,
            missing_conditions=parsed.missing_conditions,
            cached=cached,
        )

    @staticmethod
    def _parse(raw: str, request: JudgeRequest) -> tuple[_JudgeOutput | None, str | None]:
        try:
            out = _JudgeOutput.model_validate(json.loads(_FENCE.sub("", raw)))
        except (ValueError, ValidationError):
            return None, "JUDGE_OUTPUT_INVALID"
        known = {q.evidence_span_id for q in request.evidence}
        if unknown := set(out.evidence_span_ids) - known:
            return None, f"JUDGE_CITED_UNKNOWN_SPAN:{','.join(sorted(unknown))}"
        if out.verdict in ("SUPPORTS", "REFUTES") and not out.evidence_span_ids:
            return None, "JUDGE_VERDICT_WITHOUT_CITATION"
        return out, None


def build_judge(config: JudgeConfig, client: ChatClient | None = None, cache: JudgeCache | None = None) -> SemanticJudge:
    if config.kind == "lexical":
        return LexicalGroundingJudge()
    if client is None:
        client = OpenRouterChatClient(provider=config.provider, timeout_seconds=config.request_timeout_seconds)
    return LLMSemanticJudge(client, config, cache)
