"""Module 2 transport where the model answers through files (e.g. a Claude Code sub-agent).

`send` writes the request (model, max_tokens, messages; same body as the router backend, schema stated
in a system message) to `<dir>/pending/<key>.json` and waits, like an HTTP call, for the raw model
output in `<dir>/answers/<key>.txt` (key = hash of the body). No answer within
`request_timeout_seconds` -> MODEL_OUTCOME_UNKNOWN, exactly like a timeout. Every answer is one model
call in the run budget. The responder has no token accounting, so usage stays unknown and the
reservation is kept (conservative).
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from medevolve.ingestion.models import canonical

from ..errors import ExtractionError
from .openai_compatible import FENCED, OpenAICompatibleBackend


class ExchangeBackend(OpenAICompatibleBackend):
    def __init__(self, profile, *, poll_seconds=1.0, sleep=time.sleep):
        self.config = profile.config.backend
        exchange = self.config.exchange
        if exchange is None:
            raise ValueError("profile backend.exchange is required for the file-exchange transport")
        self.dir = Path(exchange.directory)
        self.api_key, self.client, self.owns_client, self.endpoint = None, None, False, None
        self.poll_seconds, self.sleep = poll_seconds, sleep

    def close(self):
        pass

    def doctor(self):
        exchange = self.config.exchange
        self.endpoint = {"provider_name": self.config.provider, "context_length": exchange.context_length}
        return {"model": self.config.model_id, "provider": self.config.provider, "exchange_dir": str(self.dir),
                "responder": exchange.responder, "endpoint": self.endpoint, "paid_generations": 0, "errors": [], "ready": True}

    def preflight(self):
        return self.doctor()

    def send(self, body):
        key = hashlib.sha256(canonical(body)).hexdigest()[:24]
        pending, answer = self.dir / "pending" / f"{key}.json", self.dir / "answers" / f"{key}.txt"
        if not answer.exists() and not pending.exists():
            pending.parent.mkdir(parents=True, exist_ok=True)
            request = {"key": key, "answer_file": f"answers/{key}.txt", "model": body.get("model"),
                       "max_tokens": body.get("max_tokens"), "messages": body.get("messages")}
            tmp = pending.with_suffix(".tmp")
            tmp.write_text(json.dumps(request, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(pending)
        deadline = time.monotonic() + self.config.request_timeout_seconds
        while not answer.exists():
            if time.monotonic() >= deadline:
                raise ExtractionError("MODEL_OUTCOME_UNKNOWN", details={"exception_type": "ExchangeTimeout", "key": key})
            self.sleep(self.poll_seconds)
        self.sleep(0.2)  # let the responder finish writing
        content = answer.read_text(encoding="utf-8")
        response = {"http_status": 200, "model": self.config.exchange.responder, "finish_reason": "stop",
                    "content": content, "exchange_key": key, "test_double": False}
        match = FENCED.fullmatch(content.strip())
        if match:
            response.update(content=match.group(1), unwrapped_markdown_fence=True)
        return response
