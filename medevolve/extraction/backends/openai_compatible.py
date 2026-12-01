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


def reasoning_outside_completion(usage, details):
    """Reasoning tokens NOT already counted in `completion_tokens` (charged as output on top of it).

    OpenAI convention (Qwen Cloud / DashScope): `completion_tokens` includes the reasoning tokens and
    `completion_tokens_details.text_tokens` + `reasoning_tokens` add up to it -> 0. Without `text_tokens`,
    the router heuristic stands: reasoning reported apart while `total_tokens` = prompt + completion
    (seen on 9router -> Gemini) -> the reasoning tokens. Counting them twice made every long call of a
    reasoning model on Qwen Cloud "exceed its reservation" and stop the run (2026-11-28)."""
    reasoning = details.get("reasoning_tokens") if type(details.get("reasoning_tokens")) is int else 0
    if not reasoning:
        return 0
    text = details.get("text_tokens")
    if type(text) is int and reasoning + text <= usage["completion_tokens"] + 1:
        return 0
    return reasoning if usage.get("total_tokens") == usage["prompt_tokens"] + usage["completion_tokens"] else 0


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
        # A router lists model ids, not their parameters. Tool calling (the EXT-FULL controller) and the JSON
        # contract are checked on each response instead: no single take_extraction_action call ->
        # INVALID_MODEL_ACTION, a non-schema reply -> OUTPUT_SCHEMA_INVALID (never executed). Without
        # this the adaptive controller refused every router run up front (MODEL_TOOL_CALLING_UNSUPPORTED).
        self.endpoint = {"provider_name": self.config.provider, "context_length": endpoint.context_length,
                         "supported_parameters": ["tools", "tool_choice", "response_format"]}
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
        if self.config.reasoning_effort is not None:
            body["reasoning_effort"] = self.config.reasoning_effort
        if self.config.enable_thinking is not None:
            body["enable_thinking"] = self.config.enable_thinking
        return body

    def tool_body(self, messages, schema):
        # The controller answers with a tool call, not a JSON reply: no JSON output contract message, and the
        # tool schema in the subset Gemini function declarations accept (refs inlined, const -> enum,
        # oneOf -> anyOf, no discriminator; as the Module 1 controller). The arguments are still validated
        # against ControllerDraft by `decode`.
        from medevolve.ingestion.controller import router_tool_schema
        body = OpenRouterBackend.body(self, messages, schema, "controller_action")
        del body["response_format"]
        for key in ("provider", "reasoning", "usage"):
            body.pop(key, None)
        body["stream"] = False
        if self.config.reasoning_effort is not None:
            body["reasoning_effort"] = self.config.reasoning_effort
        if self.config.enable_thinking is not None:
            body["enable_thinking"] = self.config.enable_thinking
        parameters = router_tool_schema(strict_schema(schema))
        parameters["properties"]["arguments"] = controller_arguments_schema()
        body["tools"] = [{"type": "function", "function": {"name": "take_extraction_action", "description": "Choose one scoped extraction action from observations.", "parameters": parameters}}]
        body["tool_choice"] = "auto"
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
            output = usage["completion_tokens"] + reasoning_outside_completion(usage, details)
            response = {**response, "usage": {**usage, "total_tokens": usage["prompt_tokens"] + output,
                                              "cost": (usage["prompt_tokens"] * self.config.input_price_per_million + output * self.config.output_price_per_million) / 1_000_000,
                                              "cost_source": "ESTIMATED_FROM_PROFILE_NOMINAL_PRICES"}}
        return response

    def check_identity(self, response):
        if not response.get("model"):
            raise ExtractionError("MODEL_IDENTITY_MISMATCH")

    def decode(self, response, model):
        from ..models import ControllerDraft
        if model is ControllerDraft:
            response = select_controller_arguments(response)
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


def controller_arguments_schema():
    """`arguments` of the controller tool for a router: one object with the fields of every action.

    The contract is a union of argument models that do not name their action. Gemini behind a router, given
    that union as anyOf, filled the first variant ({unit_id}) for every action (REPAIR_RECORDS without
    draft_id, REQUEST_REVIEW without unresolved_ids: ACTION_ARGUMENTS_MISMATCH, 7/7 controller calls on
    2026-11-26). Here the action -> fields map is stated in the schema; `select_controller_arguments` keeps
    the chosen action's fields and ControllerDraft still validates them strictly."""
    from medevolve.ingestion.controller import router_tool_schema
    from ..models import CONTROLLER_ARGUMENTS
    properties = {}
    for args_model in CONTROLLER_ARGUMENTS.values():
        properties.update(router_tool_schema(strict_schema(args_model.model_json_schema()))["properties"])
    fields = "; ".join(f"{action}: {', '.join(m.model_fields)}" for action, m in CONTROLLER_ARGUMENTS.items())
    return {"type": "object", "properties": properties,
            "description": "Fill exactly the fields of the chosen action (all of them, nothing else): " + fields}


def select_controller_arguments(response):
    """The chosen action's argument fields only (unused merged fields, e.g. nulls, are dropped)."""
    from ..models import CONTROLLER_ARGUMENTS
    calls = response.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict) or not isinstance(calls[0].get("function"), dict):
        return response
    raw = calls[0]["function"].get("arguments")
    try:
        value = dict(raw) if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        return response
    expected = CONTROLLER_ARGUMENTS.get(value.get("action")) if isinstance(value, dict) else None
    if expected is None or not isinstance(value.get("arguments"), dict):
        return response
    value["arguments"] = {k: v for k, v in value["arguments"].items() if k in expected.model_fields and v is not None}
    call = {**calls[0], "function": {**calls[0]["function"], "arguments": json.dumps(value, ensure_ascii=False)}}
    return {**response, "tool_calls": [call]}
