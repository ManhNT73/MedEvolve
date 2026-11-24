"""Module 2 transport through a self-hosted OpenAI-compatible router (e.g. 9router).

Same request/response/decoding contract as `OpenRouterBackend` (strict JSON-schema output, receipts,
budget), minus what only OpenRouter offers: there is no provider pin, no per-endpoint price/revision
listing and no `reasoning` switch. The router decides the upstream model behind `model_id` (a combo can
change without notice), so the upstream name is recorded per call (`model` in the stored response) and
not required to equal `model_id`. Preflight is read-only: `GET /models` must list `model_id`.
Prices in such a profile are nominal accounting ceilings for the run budget, not what the router bills.
"""
from __future__ import annotations

import json
import os
import re

import httpx

from ..errors import ExtractionError
from .openrouter import OpenRouterBackend, strict_schema

SCHEMA_INSTRUCTION = (
    "Output contract ({name}): reply with exactly one JSON object that validates against this JSON Schema. "
    "Use only the keys it defines, include every required key (null where allowed), no markdown, no prose.\n"
    "{schema}"
)
FENCED = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n?```", re.DOTALL)


class OpenAICompatibleBackend(OpenRouterBackend):
    def __init__(self, profile, *, client=None, api_key=None):
        self.config = profile.config.backend
        endpoint = self.config.endpoint
        if endpoint is None:
            raise ValueError("profile backend.endpoint is required for an OpenAI-compatible router")
        self.api_key = os.environ.get(endpoint.api_key_env) if api_key is None else api_key
        self.client = client or httpx.Client(base_url=endpoint.resolve_base_url(), timeout=self.config.request_timeout_seconds, trust_env=False)
        self.owns_client = client is None
        self.endpoint = None

    def doctor(self):
        endpoint = self.config.endpoint
        errors = []
        report = {"model": self.config.model_id, "provider": self.config.provider,
                  **({"base_url": endpoint.base_url} if endpoint.base_url else {"base_url_env": endpoint.base_url_env}),
                  "api_key_env": endpoint.api_key_env, "api_key_visible": bool(self.api_key), "paid_generations": 0}
        if not self.api_key:
            errors.append("API_KEY_REQUIRED")
        else:
            try:
                response = self.client.get("/models", headers={"Authorization": "Bearer " + self.api_key})
                if response.status_code in (401, 403):
                    errors.append("API_KEY_AUTHENTICATION_FAILED")
                response.raise_for_status()
                served = {m.get("id") for m in response.json().get("data", []) if isinstance(m, dict)}
                if self.config.model_id not in served:
                    errors.append("MODEL_NOT_SERVED")
            except (httpx.HTTPError, ValueError, AttributeError, TypeError):
                if not errors:
                    errors.append("PROVIDER_PREFLIGHT_FAILED")
        self.endpoint = {"provider_name": self.config.provider, "context_length": endpoint.context_length}
        report["endpoint"] = self.endpoint
        report["errors"], report["ready"] = errors, not errors
        return report

    def preflight(self):
        if not self.api_key:
            raise ExtractionError("API_KEY_REQUIRED")
        return super().preflight()

    def body(self, messages, schema, name):
        # Routers may drop `response_format` on the way upstream (observed: 9router -> Gemini invented its
        # own keys), so the same strict schema is also stated in a system message. Decoding is unchanged.
        contract = {"role": "system", "content": SCHEMA_INSTRUCTION.format(
            name=name, schema=json.dumps(strict_schema(schema), ensure_ascii=False, separators=(",", ":")))}
        body = super().body([*messages, contract], schema, name)
        for key in ("provider", "reasoning", "usage"):
            body.pop(key, None)
        body["stream"] = False
        return body

    def send(self, body):
        response = super().send(body)
        # Stored without the markdown wrapper some upstreams add, so `verify`/replay read the same JSON.
        content = response.get("content")
        if isinstance(content, str) and (match := FENCED.fullmatch(content.strip())):
            response = {**response, "content": match.group(1), "unwrapped_markdown_fence": True}
        usage = response.get("usage")
        # Routers report tokens but no price. Without `cost` the budget ledger keeps the whole (output-max)
        # reservation of every call; so the cost is estimated from the real token counts and the profile's
        # nominal prices, and marked as such. Reasoning tokens are charged as output when reported apart.
        if isinstance(usage, dict) and "cost" not in usage and type(usage.get("prompt_tokens")) is int and type(usage.get("completion_tokens")) is int:
            details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
            reasoning = details.get("reasoning_tokens") if type(details.get("reasoning_tokens")) is int else 0
            output = usage["completion_tokens"] + (reasoning if usage.get("total_tokens") == usage["prompt_tokens"] + usage["completion_tokens"] else 0)
            response = {**response, "usage": {**usage, "total_tokens": usage["prompt_tokens"] + output,
                                              "cost": (usage["prompt_tokens"] * self.config.input_price_per_million + output * self.config.output_price_per_million) / 1_000_000,
                                              "cost_source": "ESTIMATED_FROM_PROFILE_NOMINAL_PRICES"}}
        return response

    def check_identity(self, response):
        if not response.get("model"):
            raise ExtractionError("MODEL_IDENTITY_MISMATCH")

    def decode(self, response, model):
        # Upstreams behind a router may ignore `response_format` and wrap the JSON in one markdown fence.
        # Only that wrapper is removed; the schema check that follows is unchanged.
        if response.get("finish_reason") == "max_tokens":  # Gemini's name for `length` (seen: reasoning ate the budget)
            response = {**response, "native_finish_reason": "max_tokens"}
        content = response.get("content")
        if isinstance(content, str):
            match = FENCED.fullmatch(content.strip())
            if match:
                response = {**response, "content": match.group(1), "unwrapped_markdown_fence": True}
        return super().decode(response, model)
