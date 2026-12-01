"""Cached, versioned model calls with one error policy for every evaluation.

- Request cap reached (`RequestCapExceeded`) -> `FatalJudgeError`: the whole step stops.
- The provider refuses the judge (HTTP 401/402/403/429, or a router error whose body says "quota") ->
  `JudgeRefused`: no further request goes to that judge; the CLI goes on with the others.
- Any other failure (timeout, 5xx, malformed body) -> an error code; the items are recorded as ERROR and
  asked again on the next run.
- Only answers that parse are cached, so a malformed answer is asked again next time. It is handed to
  `on_reject` (the CLI appends it to `rejects.jsonl`) because it is kept nowhere else.
"""

from __future__ import annotations

import re
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import httpx

from kg_eval import PROMPT_DIR
from kg_eval.core.endpoints import JudgeEndpoint
from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.llm import ChatClient, ChatCompletion, RequestCapExceeded, ResponseCache

STOP_HTTP_STATUSES = {401, 402, 403, 429}  # auth, billing, quota: stop asking this judge
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class FatalJudgeError(RuntimeError):
    """Stop the step: request cap reached."""


class JudgeRefused(FatalJudgeError):
    """The provider refused this judge (auth, billing, quota): no further request goes to it."""


def strip_think(raw: str) -> str:
    """The answer without the <think>…</think> blocks some models put in the content."""
    return _THINK.sub("", raw)


def load_prompt(version: str) -> str:
    path = PROMPT_DIR / f"{version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown prompt version {version!r}")
    return path.read_text(encoding="utf-8")


def _is_quota(response: httpx.Response) -> bool:
    """Routers wrap an upstream quota error in another status (seen: 503 carrying '[429]: ... quota reached')."""
    try:
        return "quota" in response.text.lower()
    except Exception:  # body not readable
        return False


def call_model(endpoint: JudgeEndpoint, client: ChatClient, messages: list[dict[str, str]]) -> ChatCompletion | str:
    """The completion, or an error code 'UNAVAILABLE:…'. Stop conditions raise (module docstring)."""
    try:
        return client.complete(model=endpoint.model, messages=messages, temperature=endpoint.temperature,
                               max_tokens=endpoint.max_output_tokens)
    except RequestCapExceeded as exc:
        raise FatalJudgeError(str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in STOP_HTTP_STATUSES or _is_quota(exc.response):
            raise JudgeRefused(f"{endpoint.name}: HTTP {status}" + (" (quota)" if _is_quota(exc.response) else "")) from exc
        return f"UNAVAILABLE:HTTP_{status}"
    except Exception as exc:  # timeout, connection error, malformed body
        return f"UNAVAILABLE:{type(exc).__name__}"


@dataclass(frozen=True)
class Answer:
    text: str
    cached: bool
    model_version: str | None = None


class PromptedModel:
    """An endpoint with a versioned prompt and a response cache. Subclasses set `task` and `default_prompt` and
    build the messages; the cache key is the identity (task, endpoint, prompt version and hash) plus the call's
    payload."""

    task: str = ""
    default_prompt: str = ""

    def __init__(self, endpoint: JudgeEndpoint, client: ChatClient | None, cache: ResponseCache, *,
                 prompt_version: str | None = None, on_reject: Callable[[dict[str, Any]], None] | None = None):
        self.endpoint, self.client, self.cache, self.on_reject = endpoint, client, cache, on_reject
        self.prompt_version = prompt_version or self.default_prompt
        self.prompt = load_prompt(self.prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)

    def identity(self) -> dict[str, Any]:
        return {"task": self.task, **self.endpoint.identity(), "prompt_version": self.prompt_version,
                "prompt_hash": self.prompt_hash}

    def key(self, payload: dict[str, Any]) -> str:
        return stable_hash({**self.identity(), **payload})

    def has(self, key: str) -> bool:
        return self.cache.get(key) is not None

    def ask(self, key: str, messages: Callable[[], list[dict[str, str]]]) -> Answer | str:
        """The cached answer, else the model's (not cached yet: call `keep` once it parses), else an error code
        ('NO_CLIENT' when no client was given, 'UNAVAILABLE:…')."""
        raw = self.cache.get(key)
        if raw is not None:
            return Answer(raw, cached=True)
        if self.client is None:
            return "NO_CLIENT"
        completion = call_model(self.endpoint, self.client, messages())
        if isinstance(completion, str):
            return completion
        return Answer(completion.text, cached=False, model_version=completion.model_version)

    def keep(self, key: str, answer: Answer) -> None:
        if not answer.cached:
            self.cache.put(key, answer.text)

    def reject(self, answer: Answer, error: str, **context: Any) -> None:
        """Hand a fresh malformed answer to `on_reject` (a cached one was already logged when it came in)."""
        if self.on_reject is not None and not answer.cached:
            self.on_reject({"task": self.task, "judge": self.endpoint.name, "error": error,
                            "model_version": answer.model_version, **context, "raw": answer.text})


def run_parallel(fn: Callable[[Any], Any], items: Sequence[Any], *, workers: int = 1,
                 on_result: Callable[[Any], None] | None = None) -> list[Any]:
    """fn over items, results in item order. `on_result` runs in the calling thread after each item (so it may
    save progress without a lock). FatalJudgeError propagates once the calls in flight are done; calls not yet
    started are cancelled."""
    done: dict[int, Any] = {}

    def finish(i: int, result: Any) -> None:
        done[i] = result
        if on_result is not None:
            on_result(result)

    if workers <= 1:
        for i, item in enumerate(items):
            finish(i, fn(item))
    else:
        fatal: FatalJudgeError | None = None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fn, item): i for i, item in enumerate(items)}
            for future in as_completed(futures):
                try:
                    finish(futures[future], future.result())
                except FatalJudgeError as exc:
                    if fatal is None:
                        fatal = exc
                        for f in futures:
                            f.cancel()
                except CancelledError:
                    pass
        if fatal is not None:
            raise fatal
    return [done[i] for i in sorted(done)]
