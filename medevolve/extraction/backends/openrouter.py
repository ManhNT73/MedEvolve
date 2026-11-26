"""Pinned OpenRouter JSON-schema transport with read-only preflight."""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from medevolve.llm import _completion_json

from ..errors import ExtractionError


def strict_schema(schema):
    if isinstance(schema, dict):
        result = {}
        for key, value in schema.items():
            if key in {"default", "title"}:
                continue
            if key in {"properties", "$defs"}:
                result[key] = {name: strict_schema(child) for name, child in value.items()}
            else:
                result[key] = strict_schema(value)
        if result.get("type") == "object" and "properties" in result:
            result["additionalProperties"] = False
            result["required"] = list(result["properties"])
        return result
    if isinstance(schema, list):
        return [strict_schema(item) for item in schema]
    return schema


class OpenRouterBackend:
    def __init__(self, profile, *, client=None, api_key=None):
        self.config = profile.config.backend
        self.api_key = os.environ.get("OPENROUTER_API_KEY") if api_key is None else api_key
        self.client = client or httpx.Client(base_url="https://openrouter.ai/api/v1", timeout=self.config.request_timeout_seconds, trust_env=False)
        self.owns_client = client is None
        self.endpoint = None

    def close(self):
        if self.owns_client:
            self.client.close()

    def redact(self, value):
        if isinstance(value, str):
            if self.api_key:
                value = value.replace(self.api_key, "[REDACTED]")
            return re.sub(r"sk-or-v1-[A-Za-z0-9_-]+", "[REDACTED]", value)
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, dict):
            return {key: self.redact(item) for key, item in value.items() if key.lower() not in {"authorization", "api_key", "reasoning", "reasoning_details"}}
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    def doctor(self):
        errors = []
        report = {"model": self.config.model_id, "provider": self.config.provider, "api_key_visible": bool(self.api_key), "paid_generations": 0}
        if not self.api_key:
            errors.append("OPENROUTER_API_KEY_REQUIRED")
        try:
            response = self.client.get("/models/" + self.config.model_id + "/endpoints")
            response.raise_for_status()
            data = response.json()["data"]
            endpoints = [e for e in data["endpoints"] if e.get("tag") == self.config.provider]
            if len(endpoints) != 1:
                errors.append("EXACT_PROVIDER_ENDPOINT_REQUIRED")
            else:
                endpoint = endpoints[0]
                report["endpoint"] = self.redact(endpoint)
                if self.config.revision not in endpoint.get("name", ""):
                    errors.append("MODEL_REVISION_CHANGED")
                if not {"response_format", "structured_outputs"}.issubset(endpoint.get("supported_parameters", [])):
                    errors.append("MODEL_STRUCTURED_OUTPUT_UNSUPPORTED")
                if "reasoning" not in endpoint.get("supported_parameters", []):
                    errors.append("MODEL_REASONING_CONFIG_UNSUPPORTED")
                for label, field, configured in [("INPUT", "prompt", self.config.input_price_per_million), ("OUTPUT", "completion", self.config.output_price_per_million)]:
                    observed = float(endpoint["pricing"][field]) * 1000000
                    if not math.isfinite(observed) or observed < 0 or observed > configured:
                        errors.append(label + "_PRICE_CEILING_TOO_LOW")
                if endpoint.get("status") != 0 or endpoint.get("context_length", 0) <= self.config.max_output_tokens or (endpoint.get("max_completion_tokens") is not None and endpoint["max_completion_tokens"] < self.config.max_output_tokens):
                    errors.append("PROVIDER_ENDPOINT_UNAVAILABLE")
                self.endpoint = endpoint
            if self.api_key:
                auth = self.client.get("/key", headers={"Authorization": "Bearer " + self.api_key})
                if auth.status_code != 200:
                    errors.append("API_KEY_AUTHENTICATION_FAILED")
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            errors.append("PROVIDER_PREFLIGHT_FAILED")
        report["errors"], report["ready"] = errors, not errors
        return report

    def preflight(self):
        if not self.api_key:
            raise ExtractionError("OPENROUTER_API_KEY_REQUIRED")
        report = self.doctor()
        if not report["ready"]:
            raise ExtractionError(report["errors"][0], details={"errors": report["errors"]})
        return report

    def body(self, messages, schema, name):
        return {"model": self.config.model_id, "provider": {"order": [self.config.provider], "allow_fallbacks": False, "require_parameters": True}, "messages": messages, "temperature": self.config.temperature, "max_tokens": self.config.max_output_tokens, "reasoning": {"enabled": False, "exclude": True}, "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": strict_schema(schema)}}, "usage": {"include": True}}

    def tool_body(self, messages, schema):
        body = self.body(messages, schema, "controller_action")
        del body["response_format"]
        body["tools"] = [{"type": "function", "function": {"name": "take_extraction_action", "description": "Choose one scoped extraction action from observations.", "parameters": strict_schema(schema)}}]
        body["tool_choice"] = "auto"
        return body

    def send(self, body):
        try:
            response = self.client.post("/chat/completions", json=body, headers={"Authorization": "Bearer " + self.api_key})
        except httpx.HTTPError as exc:
            raise ExtractionError("MODEL_OUTCOME_UNKNOWN", details={"exception_type": type(exc).__name__}) from exc
        unparsed = None
        try:
            raw = _completion_json(response)  # JSON, or SSE chunks joined (some routers stream anyway)
        except ValueError:
            raw, unparsed = {}, response.text[:600]
        if not isinstance(raw, dict):
            raw = {}
        result = {key: raw[key] for key in ("id", "model", "provider", "created", "usage", "system_fingerprint") if key in raw}
        if unparsed is not None:
            result["unparsed_body_head"] = unparsed
        result["http_status"] = response.status_code
        result["test_double"] = not self.owns_client
        if isinstance(raw.get("error"), dict):
            result["error"] = {key: raw["error"][key] for key in ("code", "message") if key in raw["error"]}
        choices = raw.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            result["finish_reason"] = choices[0].get("finish_reason")
            result["native_finish_reason"] = choices[0].get("native_finish_reason")
            message = choices[0].get("message")
            if isinstance(message, dict):
                result["content"] = message.get("content")
                result["refusal"] = message.get("refusal")
                if isinstance(message.get("tool_calls"), list):
                    result["tool_calls"] = message["tool_calls"]
        retry_after = response.headers.get("retry-after", "")
        if retry_after.isdigit():
            result["retry_after_seconds"] = min(int(retry_after), 60)
        elif retry_after:
            try:
                result["retry_after_seconds"] = min(max(0, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()), 60)
            except (ValueError, TypeError, OverflowError):
                pass
        return self.redact(result)

    def check_identity(self, response):
        if response.get("model") != self.config.model_id:
            raise ExtractionError("MODEL_IDENTITY_MISMATCH")
        provider = response.get("provider")
        if provider and provider.casefold() not in {self.config.provider.casefold(), self.endpoint.get("provider_name", "").casefold()}:
            raise ExtractionError("MODEL_PROVIDER_MISMATCH")

    def decode(self, response, model):
        status = response["http_status"]
        if status >= 400 or response.get("error"):
            inner_code = response.get("error", {}).get("code")
            if isinstance(inner_code, int) or isinstance(inner_code, str) and inner_code.isdigit():
                status = int(inner_code)
            code = {400: "MODEL_REQUEST_INVALID", 401: "MODEL_AUTH_FAILED", 402: "MODEL_CREDITS_EXHAUSTED", 403: "MODEL_ACCESS_DENIED", 429: "MODEL_RATE_LIMIT"}.get(status, "MODEL_5XX" if status >= 500 else "MODEL_PROVIDER_ERROR")
            raise ExtractionError(code)
        self.check_identity(response)
        if response.get("refusal") or response.get("finish_reason") == "content_filter":
            raise ExtractionError("MODEL_REFUSAL")
        if response.get("finish_reason") == "length" or response.get("native_finish_reason") in {"max_tokens", "max_output_tokens"}:
            raise ExtractionError("OUTPUT_TRUNCATED")
        from ..models import ControllerDraft
        if model is ControllerDraft:
            calls = response.get("tool_calls", [])
            if len(calls) != 1 or calls[0].get("function", {}).get("name") != "take_extraction_action":
                raise ExtractionError("INVALID_MODEL_ACTION")
            arguments = calls[0]["function"].get("arguments")
            try:
                value = dict(arguments) if isinstance(arguments,dict) else json.loads(arguments)
                # REQUEST_REVIEW supplies the same reason twice in the tool
                # contract. Retain the model's explicit nested reason when its
                # redundant top-level copy is absent; do not invent a reason.
                if isinstance(value,dict) and value.get('action') == 'REQUEST_REVIEW' and not value.get('reason_code') and isinstance(value.get('arguments'),dict):
                    value['reason_code'] = value['arguments'].get('reason_code')
                return model.model_validate(value)
            except (ValueError, TypeError) as exc:
                raise ExtractionError("INVALID_MODEL_ACTION") from exc
        if response.get("finish_reason") != "stop" or not isinstance(response.get("content"), str):
            raise ExtractionError("OUTPUT_SCHEMA_INVALID")
        try:
            return model.model_validate_json(response["content"])
        except ValueError as exc:
            # Which fields failed (v5): a repair told only "OUTPUT_SCHEMA_INVALID" could not target them.
            errors = exc.errors(include_input=False, include_url=False) if hasattr(exc, "errors") else []
            details = {"errors": [{"loc": ".".join(str(p) for p in e["loc"]), "type": e["type"], "msg": e["msg"][:200]} for e in errors[:20]], "error_count": len(errors)} if errors else {}
            raise ExtractionError("OUTPUT_SCHEMA_INVALID", details=details) from exc
