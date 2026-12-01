"""Shared OpenAI-compatible chat client (OpenRouter, as Module 1) and response cache.

Used by the Module 3 alignment agent, the Module 4 enrichment agent and the Module 5 judge. Kept deliberately small:
callers own prompts, output parsing, caching keys and budgets.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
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
        reasoning_effort: str | None = None,
        enable_thinking: bool | None = None,
    ):
        self.provider = provider
        self.reasoning_effort = reasoning_effort
        self.enable_thinking = enable_thinking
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
            "stream": False,
        }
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
        return ChatCompletion(
            text=data["choices"][0]["message"]["content"] or "", model_version=data.get("model"), usage=usage
        )


def chat_client_for(endpoint: Any) -> ChatClient:
    """Client for an agent config (Module 3 `adjudication.agent`, Module 4 `agent`, Module 5 `judge`): an
    OpenAI-compatible endpoint, OpenRouter unless `base_url` / the env var `base_url_env` names another one
    (e.g. a local router). The key comes from the env var `api_key_env` (default OPENROUTER_API_KEY) and
    never enters configs or logs."""
    key_env = getattr(endpoint, "api_key_env", None) or "OPENROUTER_API_KEY"
    api_key = os.environ.get(key_env)
    if not api_key:
        raise RuntimeError(f"{key_env} is required for LLM calls")
    base_url = getattr(endpoint, "base_url", None)
    if getattr(endpoint, "base_url_env", None):
        base_url = os.environ.get(endpoint.base_url_env, "").strip()
        if not base_url:
            raise RuntimeError(f"{endpoint.base_url_env} is required (router base URL)")
    extra = {"base_url": base_url} if base_url else {}
    return OpenRouterChatClient(provider=endpoint.provider, api_key=api_key,
                                timeout_seconds=endpoint.request_timeout_seconds,
                                reasoning_effort=getattr(endpoint, "reasoning_effort", None),
                                enable_thinking=getattr(endpoint, "enable_thinking", None), **extra)


def _completion_json(response: httpx.Response) -> dict[str, Any]:
    """The completion body. Some OpenAI-compatible routers stream (SSE) even with `stream: false`; the
    chunks are joined into one message. Anything else raises with the content type and the body head."""
    try:
        return response.json()
    except ValueError:
        pass
    text = response.text
    chunks = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
            try:
                chunks.append(json.loads(line[5:].strip()))
            except ValueError:
                break
    if chunks:
        content = "".join(
            ((c.get("choices") or [{}])[0].get("delta") or (c.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            for c in chunks)
        usage = next((c["usage"] for c in reversed(chunks) if c.get("usage")), None)
        model = next((c["model"] for c in chunks if c.get("model")), None)
        finish = next((ch[0].get("finish_reason") for c in reversed(chunks)
                       if (ch := c.get("choices")) and ch[0].get("finish_reason")), None)
        return {"model": model, "usage": usage, "streamed": True,
                "choices": [{"message": {"content": content}, "finish_reason": finish}]}
    raise ValueError(f"completion body is not JSON (content-type {response.headers.get('content-type')!r}, "
                     f"{len(text)} chars): {text[:600]!r}")


class AnswerPending(RuntimeError):
    """The request was written to the exchange; run again once it has been answered."""


class ExchangeChatClient:
    """The model runs outside this process (e.g. a Claude Code sub-agent) and answers through files.

    Each request is written to `<dir>/pending/<key>.json` (model, messages, max_tokens) and raises
    `AnswerPending`; the responder writes the raw answer to `<dir>/answers/<key>.txt`; the next run
    reads it. `key` = hash of model + messages + max_tokens, so a re-run asks the same question with the
    same key. Every answer file counts toward `max_answers` (the request cap); no new request is written
    once answered + still-pending requests reach it.
    """

    def __init__(self, directory: str | Path, *, max_answers: int, responder: str, wait_seconds: float = 0) -> None:
        # wait_seconds > 0: block until the answer arrives (the responder runs concurrently), like an HTTP
        # call; no answer in time -> TimeoutError. 0: raise AnswerPending at once (run again in rounds).
        self.dir, self.max_answers, self.responder, self.wait_seconds = Path(directory), max_answers, responder, wait_seconds
        self.pending_dir, self.answers_dir = self.dir / "pending", self.dir / "answers"

    def answered(self) -> list[str]:
        return sorted(p.stem for p in self.answers_dir.glob("*.txt")) if self.answers_dir.exists() else []

    def waiting(self) -> list[str]:
        done = set(self.answered())
        found = sorted(p.stem for p in self.pending_dir.glob("*.json")) if self.pending_dir.exists() else []
        return [k for k in found if k not in done]

    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        import hashlib

        request = {"model": model, "max_tokens": max_tokens, "messages": messages}
        key = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]
        answer = self.answers_dir / f"{key}.txt"
        if answer.exists():
            return ChatCompletion(text=answer.read_text(encoding="utf-8"), model_version=self.responder)
        if not (self.pending_dir / f"{key}.json").exists():
            if len(self.answered()) + len(self.waiting()) >= self.max_answers:
                raise RequestCapExceeded(f"request cap reached ({self.max_answers} answers incl. pending)")
            self.pending_dir.mkdir(parents=True, exist_ok=True)
            (self.pending_dir / f"{key}.json").write_text(
                json.dumps({"key": key, "answer_file": f"answers/{key}.txt", **request}, ensure_ascii=False, indent=2),
                encoding="utf-8")
        if self.wait_seconds <= 0:
            raise AnswerPending(key)
        import time

        deadline = time.monotonic() + self.wait_seconds
        while not answer.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no answer for {key} within {self.wait_seconds}s")
            time.sleep(1)
        time.sleep(0.2)
        return ChatCompletion(text=answer.read_text(encoding="utf-8"), model_version=self.responder)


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


def replace_file(tmp: Path, path: Path, *, attempts: int = 40, delay: float = 0.05) -> None:
    """`os.replace` that survives a reader holding the target open on Windows (PermissionError, WinError 5/32,
    e.g. a monitor reading the cache): retried for up to ~2 s, then raised. A live run crashed on this
    (2026-11-29) after an hour of model calls."""
    for attempt in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)


class FileResponseCache(InMemoryResponseCache):
    """JSON-file cache so live runs can be repeated without paying again for the same calls.

    Keys already include model + prompt hash + input hash (callers build them), so a change of
    model or prompt never hits a stale entry. Written atomically after every put.
    """

    def __init__(self, path: str | Path) -> None:
        super().__init__()
        self.path = Path(path)
        self._lock = threading.Lock()  # agents may call from several threads (parallel mentions / judge prefetch)
        if self.path.exists():
            self._data.update(json.loads(self.path.read_text(encoding="utf-8")))

    def put(self, key: str, raw_output: str) -> None:
        with self._lock:
            super().put(key, raw_output)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            replace_file(tmp, self.path)


class RequestCapExceeded(RuntimeError):
    pass


class CacheMiss(RuntimeError):
    """Replay mode: the answer is not cached and no model may be called."""


class CacheOnlyChatClient:
    """Stands behind a response cache in replay runs: cached answers are served by the caller, so
    reaching this client means a cache miss. It never sends anything; callers treat the error like a
    provider failure (Module 3 degrades to the rule verdict + review), and `misses` is reported."""

    def __init__(self) -> None:
        self.misses = 0

    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        self.misses += 1
        raise CacheMiss(f"no cached answer for model {model} (replay mode: no model call)")


_LEDGER_LOCKS: dict[str, threading.Lock] = {}
_LEDGER_LOCKS_GUARD = threading.Lock()


def _ledger_lock(path: Path) -> threading.Lock:
    """One lock per ledger file in this process: the clients sharing a ledger (Module 3/4 agents, judge)
    may be called from several threads at once."""
    key = str(path.resolve())
    with _LEDGER_LOCKS_GUARD:
        return _LEDGER_LOCKS.setdefault(key, threading.Lock())


class CappedChatClient:
    """Hard cap on model requests across runs: the count lives in a JSON ledger next to the outputs.

    A slot is taken (and written) BEFORE the request is sent, so a crash or timeout never lets a run
    exceed the cap. Cached answers never reach this client, so they cost nothing. Taking a slot and
    recording the outcome are each done under the ledger's lock (thread-safe); the request itself is not.
    """

    def __init__(self, inner: ChatClient, *, max_requests: int, ledger_path: str | Path,
                 retry_delays: tuple[float, ...] = (), sleep: Any = time.sleep) -> None:
        self.inner, self.max_requests, self.path = inner, max_requests, Path(ledger_path)
        # After a transient provider error (`is_transient_error`) the request is sent again after
        # `retry_delays[i]` seconds; every attempt takes its own slot, so the cap counts real requests.
        self.retry_delays, self._sleep = tuple(retry_delays), sleep
        self.retried = 0
        self.calls: list[dict[str, Any]] = []
        self._lock = _ledger_lock(self.path)
        self._load()

    def _load(self) -> None:
        # Re-read before every request: several clients (e.g. the Module 3 and Module 4 agents) may share
        # one ledger and therefore one cap.
        if self.path.exists():
            self.calls = json.loads(self.path.read_text(encoding="utf-8"))["calls"]

    @property
    def used(self) -> int:
        self._load()
        return len(self.calls)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"max_requests": self.max_requests, "calls": self.calls}, indent=2), encoding="utf-8")
        replace_file(tmp, self.path)

    def _record(self, n: int, update: dict[str, Any]) -> None:
        """Write the outcome of request `n` (re-read first: other clients/threads may have appended)."""
        with self._lock:
            self._load()
            entry = next((c for c in self.calls if c.get("n") == n), None)
            if entry is None:  # ledger replaced under us: keep the outcome anyway
                entry = {"n": n}
                self.calls.append(entry)
            entry.update(update)
            self._save()

    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        for attempt in range(len(self.retry_delays) + 1):
            try:
                return self._send(model=model, messages=messages, temperature=temperature, max_tokens=max_tokens)
            except RequestCapExceeded:
                raise
            except Exception as exc:
                if attempt == len(self.retry_delays) or not is_transient_error(exc):
                    raise
                self.retried += 1
                self._sleep(self.retry_delays[attempt])
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        with self._lock:
            self._load()
            if len(self.calls) >= self.max_requests:
                raise RequestCapExceeded(f"request cap reached ({len(self.calls)}/{self.max_requests}, ledger {self.path})")
            n = len(self.calls) + 1
            self.calls.append({"n": n, "model": model, "status": "SENT"})
            self._save()
        try:
            result = self.inner.complete(model=model, messages=messages, temperature=temperature, max_tokens=max_tokens)
        except Exception as exc:
            update: dict[str, Any] = {"status": f"ERROR:{type(exc).__name__}"}
            response = getattr(exc, "response", None)
            if response is not None:  # httpx.HTTPStatusError: keep what the endpoint said (never our headers)
                update["http_status"] = response.status_code
                update["error_body"] = response.text[:1000]
            else:
                update["error"] = str(exc)[:1000]
            self._record(n, update)
            raise
        self._record(n, {"status": "OK", "model_version": result.model_version, "usage": result.usage})
        return result


def is_transient_error(exc: BaseException) -> bool:
    """Worth asking again: timeouts, broken connections, HTTP 5xx and 408. Not 4xx refusals (e.g. a content
    filter) and not 429: a rate/quota limit stops the run (it is never retried silently)."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status >= 500 or status == 408
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def strip_json_fence(raw: str) -> str:
    """Remove a Markdown code fence some models wrap around JSON output."""
    return _FENCE.sub("", raw)
