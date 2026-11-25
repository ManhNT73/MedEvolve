from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

import httpx
from pydantic import ValidationError

from .models import AcquisitionDecision, AcquisitionPlan, ControllerDraft, canonical, digest, uid, utcnow
from .network import AcquisitionError, Budget
from .runtime import TERMINAL


class OpenRouterController:
    def __init__(self, pipeline, *, client=None, api_key=None):
        self.pipeline = pipeline
        self.state, self.artifacts = pipeline.state, pipeline.artifacts
        self.config = pipeline.experiment.llm
        if self.config is None:
            raise AcquisitionError("MODEL_CONFIGURATION_REQUIRED")
        # An OpenAI-compatible endpoint other than OpenRouter (e.g. a 9router) when the config names one.
        self.custom_endpoint = bool(self.config.base_url or self.config.base_url_env)
        base_url = self.config.base_url or (os.environ.get(self.config.base_url_env, "") if self.config.base_url_env else "") or "https://openrouter.ai/api/v1"
        if self.custom_endpoint and base_url == "https://openrouter.ai/api/v1":
            base_url = ""
        self.api_key = api_key or os.environ.get(self.config.api_key_env or "OPENROUTER_API_KEY")
        self.client = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=self.config.request_timeout_seconds, trust_env=False)
        self.is_test_double = client is not None
        self.checked = False

    def close(self):
        self.client.close()

    def preflight(self):
        if self.checked:
            return
        if not self.api_key:
            raise AcquisitionError("OPENROUTER_API_KEY_REQUIRED" if not self.config.api_key_env else "API_KEY_REQUIRED", details={"env": self.config.api_key_env})
        if self.custom_endpoint and not self.is_test_double and not str(self.client.base_url).startswith("http"):
            raise AcquisitionError("CONTROLLER_ENDPOINT_REQUIRED", details={"env": self.config.base_url_env})
        response = self.client.get("/models", headers={"Authorization": "Bearer " + self.api_key})
        response.raise_for_status()
        models = response.json().get("data", [])
        found = next((m for m in models if m["id"] == self.config.model), None)
        if self.custom_endpoint:
            # A router lists its model ids but not their parameters: tool calling is checked on the
            # first response instead (no tool call -> INVALID_MODEL_ACTION, never executed).
            if found is None:
                raise AcquisitionError("MODEL_NOT_AVAILABLE", details={"model": self.config.model})
            self.checked = True
            return
        if found is None or "tools" not in found.get("supported_parameters", []):
            raise AcquisitionError("MODEL_TOOL_CALLING_UNSUPPORTED")
        if self.config.reasoning_enabled is not None:
            if "reasoning" not in found.get("supported_parameters", []):
                raise AcquisitionError("MODEL_REASONING_CONFIG_UNSUPPORTED")
            if self.config.reasoning_enabled is False and found.get("reasoning", {}).get("mandatory"):
                raise AcquisitionError("MODEL_REASONING_REQUIRED")
        self.checked = True

    def redact(self, value):
        if isinstance(value, str):
            if self.api_key:
                value = value.replace(self.api_key, "[REDACTED]")
            return re.sub(r"sk-or-v1-[A-Za-z0-9_-]+", "[REDACTED]", value)
        if isinstance(value, list):
            return [self.redact(v) for v in value]
        if isinstance(value, dict):
            return {k: self.redact(v) for k, v in value.items()}
        return value

    def public_response(self, result, http_status=200):
        """Persist visible output and diagnostic metadata, never hidden reasoning."""
        if not isinstance(result, dict):
            return {"http_status": http_status, "response_error": "MODEL_RESPONSE_INVALID_JSON"}
        public = {k: result[k] for k in ("id", "model", "provider", "created", "usage", "system_fingerprint") if k in result}
        public["http_status"] = http_status
        if isinstance(result.get("error"), dict):
            public["error"] = {k: result["error"][k] for k in ("code", "message") if k in result["error"]}
        choices = result.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            first = choices[0]
            public["finish_reason"] = first.get("finish_reason")
            public["native_finish_reason"] = first.get("native_finish_reason")
            message = first.get("message")
            if isinstance(message, dict):
                public["tool_calls"] = message.get("tool_calls") or []
                if isinstance(message.get("content"), str):
                    public["content"] = message["content"][:4000]
        return self.redact(public)

    def record_received(self, run_id, call_id, metadata, reserved_tokens, reserved_cost):
        usage = metadata.get("usage") if isinstance(metadata.get("usage"), dict) else {}
        tokens, cost = usage.get("total_tokens"), usage.get("cost")
        token_reported = type(tokens) is int and tokens >= 0
        cost_reported = type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
        tokens = tokens if token_reported else reserved_tokens
        cost = cost if cost_reported else reserved_cost
        accounting = {"tokens_reported": token_reported, "cost_reported": cost_reported}
        uri = self.artifacts.json({"draft": None, "response": metadata, "accounting": accounting, "model": self.config.model, "provider": self.config.provider, "test_double": self.is_test_double})
        with self.state.transaction():
            used = Budget(self.state, run_id).snapshot()
            used["tokens"] = used.get("tokens", 0) - reserved_tokens + tokens
            used["cost_usd"] = used.get("cost_usd", 0) - reserved_cost + cost
            self.state.db.execute("UPDATE ingestion_runs SET budget=? WHERE run_id=?", (canonical(used).decode(), run_id))
            self.state.db.execute("UPDATE model_calls SET status='RECEIVED',response_uri=?,usage=? WHERE call_id=?", (uri, canonical({**usage, "accounting": accounting}).decode(), call_id))

    def decode_received(self, call):
        saved = self.artifacts.load(call["response_uri"])
        metadata = saved["response"]
        diagnostic = None
        status = "REJECTED"
        http_status = metadata.get("http_status", 200)
        if http_status >= 400 or metadata.get("error"):
            provider_code = metadata.get("error", {}).get("code", http_status)
            codes = {"400": "OPENROUTER_REQUEST_INVALID", "401": "OPENROUTER_AUTH_FAILED", "402": "OPENROUTER_CREDITS_EXHAUSTED", "403": "OPENROUTER_ACCESS_DENIED", "429": "OPENROUTER_RATE_LIMITED"}
            code = codes.get(str(provider_code), codes.get(str(http_status), "OPENROUTER_PROVIDER_ERROR"))
            diagnostic = {"error_code": code, "http_status": http_status, "provider_error": metadata.get("error", {})}
            status = "PROVIDER_ERROR"
        elif metadata.get("response_error"):
            diagnostic = {"error_code": metadata["response_error"]}
        elif metadata.get("finish_reason") == "length" or metadata.get("native_finish_reason") in {"max_tokens", "max_output_tokens"}:
            diagnostic = {"error_code": "MODEL_OUTPUT_TRUNCATED", "finish_reason": metadata.get("finish_reason"), "usage": metadata.get("usage", {})}
        else:
            calls = metadata.get("tool_calls", [])
            if not isinstance(calls, list) or len(calls) != 1:
                diagnostic = {"error_code": "INVALID_MODEL_ACTION", "reason": "NO_TOOL_CALL" if not calls else "EXPECTED_ONE_TOOL_CALL", "finish_reason": metadata.get("finish_reason"), "visible_content_excerpt": metadata.get("content", "")[:500]}
            elif not isinstance(calls[0], dict) or not isinstance(calls[0].get("function"), dict) or calls[0]["function"].get("name") != "take_action":
                diagnostic = {"error_code": "INVALID_MODEL_ACTION", "reason": "UNKNOWN_TOOL"}
            else:
                arguments = calls[0]["function"].get("arguments")
                try:
                    draft = ControllerDraft.model_validate(arguments) if isinstance(arguments, dict) else ControllerDraft.model_validate_json(arguments)
                except (ValidationError, TypeError) as exc:
                    diagnostic = {"error_code": "MODEL_SCHEMA_INVALID", "validation_errors": exc.errors(include_input=False, include_context=False, include_url=False) if isinstance(exc, ValidationError) else [{"type": "arguments_type", "msg": "Tool arguments must be a JSON string or object"}]}
                else:
                    saved["draft"] = draft.model_dump()
                    uri = self.artifacts.json(saved)
                    self.state.db.execute("UPDATE model_calls SET status='RESPONDED',response_uri=? WHERE call_id=?", (uri, call["call_id"]))
                    return draft
        saved["diagnostic"] = self.redact(diagnostic)
        uri = self.artifacts.json(saved)
        self.state.db.execute("UPDATE model_calls SET status=?,response_uri=? WHERE call_id=?", (status, uri, call["call_id"]))
        self.state.audit("acquisition_controller", diagnostic["error_code"], run_id=call["run_id"], details={"call_id": call["call_id"], "response_uri": uri})
        return None

    def decide(self, run_id):
        # A received response is validated/recovered before any new model call.
        # Rejections are not executed, and each repair reserves fresh durable budget.
        rejected = []
        for call in self.state.rows("SELECT * FROM model_calls WHERE run_id=? ORDER BY created_at DESC", (run_id,)):
            if self.state.one("SELECT action_id FROM acquisition_actions WHERE run_id=? AND decision_id=?", (run_id, call["call_id"])):
                break
            if call["status"] == "RESPONDED":
                return ControllerDraft.model_validate(self.artifacts.load(call["response_uri"])["draft"]), call["call_id"]
            if call["status"] == "RECEIVED":
                draft = self.decode_received(call)
                if draft is not None:
                    return draft, call["call_id"]
                call = self.state.one("SELECT * FROM model_calls WHERE call_id=?", (call["call_id"],))
            if call["status"] in {"REJECTED", "PROVIDER_ERROR"}:
                failure = self.artifacts.load(call["response_uri"]).get("diagnostic", {})
                details = {**failure, "call_id": call["call_id"], "response_uri": call["response_uri"]}
                if call["status"] == "PROVIDER_ERROR":
                    raise AcquisitionError(failure.get("error_code", "OPENROUTER_PROVIDER_ERROR"), details=details)
                rejected.append(details)
            if call["status"] in {"RESERVED", "UNCERTAIN"}:
                raise AcquisitionError("MODEL_CALL_UNCERTAIN", details={"call_id": call["call_id"], "response_uri": call["response_uri"]})
        if len(rejected) > self.config.max_response_repairs:
            raise AcquisitionError("INVALID_MODEL_ACTION", details={"rejected_responses": len(rejected), "last_failure": rejected[0]})
        source = self.pipeline.locked_source(run_id)
        if not source.policy.allow_provider:
            raise AcquisitionError("PROVIDER_NOT_AUTHORIZED")
        try:
            self.preflight()
        except httpx.HTTPError as exc:
            raise AcquisitionError("CONTROLLER_UNAVAILABLE", details={"phase": "preflight", "exception_type": type(exc).__name__}) from exc
        prompt_path = Path(__file__).parent / "prompts" / (self.config.prompt_version + ".txt")
        if self.config.prompt_version not in {"monitoring-acquisition-v3", "monitoring-acquisition-v4", "monitoring-acquisition-v5"}:
            raise AcquisitionError("UNKNOWN_PROMPT_VERSION")
        prompt = prompt_path.read_text(encoding="utf-8")
        observation = self.pipeline.observe(run_id)
        # Exact evidence stays in immutable artifacts; these are control summaries.
        observation["due_frontier_count"] = len(observation["due_frontier"])
        observation["due_frontier"] = observation["due_frontier"][:10]
        observation["variant"] = self.pipeline.run(run_id)["variant"]
        compact = self.config.prompt_version == "monitoring-acquisition-v5"
        if compact:
            observation = control_view(observation)
        messages = [{"role": "system", "content": prompt}]
        previous = self.state.one("SELECT a.action_id,a.observation,c.response_uri FROM acquisition_actions a JOIN model_calls c ON c.call_id=a.decision_id WHERE a.run_id=? AND a.observation IS NOT NULL AND c.status='RESPONDED' ORDER BY a.created_at DESC LIMIT 1", (run_id,))
        if previous:
            prior = self.artifacts.load(previous["response_uri"])["response"].get("tool_calls", [])
            if len(prior) == 1:
                tool = dict(prior[0])
                tool["id"] = tool.get("id") or previous["action_id"]
                tool["type"] = "function"
                tool["function"] = dict(tool["function"])
                if isinstance(tool["function"].get("arguments"), dict):
                    tool["function"]["arguments"] = canonical(tool["function"]["arguments"]).decode()
                tool.pop("index", None)
                messages.append({"role": "user", "content": "Continue acquisition using this previously executed action and its tool result. Reassess the current state below."})
                messages.append({"role": "assistant", "content": None, "tool_calls": [tool]})
                content = previous["observation"]
                if compact:
                    content = canonical(shorten(json.loads(content))).decode()
                messages.append({"role": "tool", "tool_call_id": tool["id"], "content": content})
        messages.append({"role": "user", "content": canonical(observation).decode()})
        if rejected:
            messages.append({"role": "user", "content": canonical({"response_validation_feedback": rejected[0], "instruction": "The previous response was NOT executed. Correct the format and call take_action exactly once with all required fields. Even at completion, call STOP_RUN through take_action; never answer in plain text. Preserve source policy and verify remaining work."}).decode()})
        body = {
            "model": self.config.model,
            "provider": {"order": [self.config.provider], "allow_fallbacks": False, "require_parameters": True},
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "take_action", "description": "Execute one validated acquisition action based on current observation.", "parameters": ControllerDraft.model_json_schema()}}],
            "tool_choice": {"type": "function", "function": {"name": "take_action"}} if self.config.tool_choice_mode == "function" else self.config.tool_choice_mode,
            "max_tokens": self.config.max_output_tokens,
            "temperature": self.config.temperature,
            "usage": {"include": True},
        }
        if self.config.send_parallel_tool_calls:
            body["parallel_tool_calls"] = False
        if self.config.reasoning_enabled is not None:
            body["reasoning"] = {"enabled": self.config.reasoning_enabled, "exclude": True}
        if self.custom_endpoint:
            # OpenRouter-only routing/accounting fields; a router may forward them to an upstream that rejects them.
            body.pop("provider", None)
            body.pop("usage", None)
            body["stream"] = False  # a router may default to SSE, which is not a JSON body
            # Gemini behind a router accepts only an OpenAPI subset: `discriminator` is refused (400), `const`
            # is dropped silently (the model then omits the action name). Same constraints, other spelling:
            # refs inlined, const -> one-value enum, oneOf -> anyOf. The reply is still validated against
            # ControllerDraft, so nothing that is enforced changes.
            body["tools"][0]["function"]["parameters"] = router_tool_schema(body["tools"][0]["function"]["parameters"])
            if self.config.reasoning_effort is not None:
                body["reasoning_effort"] = self.config.reasoning_effort
        # UTF-8 bytes + overhead is a conservative upper bound, not a shared VI/ZH
        # character-to-token heuristic. Actual provider usage reconciles it later.
        input_bound = len(canonical(body)) + 1024
        reserved_tokens = input_bound + self.config.max_output_tokens
        reserved_cost = (input_bound * self.config.input_price_per_million + self.config.max_output_tokens * self.config.output_price_per_million) / 1e6
        call_id = uid("call")
        Budget(self.state, run_id).reserve(tokens=reserved_tokens, cost_usd=reserved_cost, decisions=1)
        self.state.db.execute("INSERT INTO model_calls VALUES(?,?,?,?,?,?,?,?,?)", (call_id, run_id, digest(body), "RESERVED", reserved_tokens, reserved_cost, None, "{}", utcnow()))
        try:
            response = self.client.post("/chat/completions", json=body, headers={"Authorization": "Bearer " + self.api_key})
        except httpx.HTTPError as exc:
            diagnostic = {"error_code": "CONTROLLER_UNAVAILABLE", "phase": "generation", "exception_type": type(exc).__name__, "message": self.redact(str(exc))[:1000]}
            uri = self.artifacts.json({"diagnostic": diagnostic, "model": self.config.model, "test_double": self.is_test_double})
            self.state.db.execute("UPDATE model_calls SET status='UNCERTAIN',response_uri=? WHERE call_id=?", (uri, call_id))
            raise AcquisitionError("CONTROLLER_UNAVAILABLE", details={**diagnostic, "call_id": call_id, "response_uri": uri}) from exc
        try:
            result = response.json()
        except ValueError:
            metadata = {"http_status": response.status_code, "response_error": "MODEL_RESPONSE_INVALID_JSON", "content": self.redact(response.text[:1000])}
        else:
            metadata = self.public_response(result, response.status_code)
        metadata["prompt_hash"] = digest(prompt)
        metadata["request_hash"] = digest(body)
        self.record_received(run_id, call_id, metadata, reserved_tokens, reserved_cost)
        return self.decide(run_id)


LIST_LIMIT, TEXT_LIMIT = 15, 1500


def shorten(value):
    """Control summary of an observation for the model: long lists keep their first LIST_LIMIT entries plus
    a count, long strings are cut. Exact evidence stays in the immutable artifacts (prompt v5)."""
    if isinstance(value, list):
        items = [shorten(v) for v in value[:LIST_LIMIT]]
        return items + ([f"... {len(value) - LIST_LIMIT} more (not shown)"] if len(value) > LIST_LIMIT else [])
    if isinstance(value, dict):
        return {k: shorten(v) for k, v in value.items()}
    if isinstance(value, str) and len(value) > TEXT_LIMIT:
        return value[:TEXT_LIMIT] + f"... [{len(value) - TEXT_LIMIT} chars cut]"
    return value


def control_view(observation):
    """Prompt v5 observation: shortened lists (observed_urls alone held hundreds of links, ~50k tokens per
    call) and `next_step_options`, the actions that make progress on the persisted state: one DISCOVER_URLS
    per open obligation, RUN_BATCH while due_frontier is not empty, STOP_RUN when nothing is left. They
    are options computed from the state, not decisions: the model still chooses and every action is
    validated as before."""
    view = shorten({k: v for k, v in observation.items() if k != "observed_urls"})
    view["observed_urls_count"] = len(observation.get("observed_urls", []))
    view["observed_urls"] = shorten(observation.get("observed_urls", []))
    options = []
    for obligation in observation.get("obligations", []):
        channel, _, endpoint = obligation.partition(":")
        options.append({"action": {"action": "DISCOVER_URLS", "channel": channel, "endpoint": endpoint},
                        "why": "clears obligation " + obligation})
    if observation.get("due_frontier_count"):
        options.append({"action": {"action": "RUN_BATCH", "max_documents": min(10, observation["due_frontier_count"])},
                        "why": f"{observation['due_frontier_count']} due URL(s) in scope"})
    if not observation.get("obligations") and not observation.get("due_frontier_count") and not observation.get("reviews"):
        options.append({"action": {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}, "why": "no obligation, due URL or open review left"})
    view["next_step_options"] = options
    return view


def router_tool_schema(schema):
    """JSON schema -> the subset Gemini function declarations accept (see the call site)."""
    defs = schema.get("$defs", {})

    def walk(value):
        if isinstance(value, list):
            return [walk(v) for v in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return walk(defs[value["$ref"].rsplit("/", 1)[-1]])
        out = {}
        for key, item in value.items():
            if key in {"$defs", "discriminator", "title"}:
                continue
            if key == "const":
                out["enum"] = [item]
            elif key == "oneOf":
                out["anyOf"] = walk(item)
            else:
                out[key] = walk(item)
        return out

    return walk(schema)


def run_agent(pipeline, run_id, *, controller=None):
    owned = controller is None
    try:
        if pipeline.run(run_id)["variant"] == "ACQ-B1" and pipeline.checkpoint(run_id).get("fixed_actions"):
            return run_fixed_plan(pipeline, run_id)
        while pipeline.run(run_id)["status"] not in TERMINAL:
            run = pipeline.run(run_id)
            checkpoint = pipeline.checkpoint(run_id)
            limits = json.loads(run["config"])["effective_limits"]
            Budget(pipeline.state, run_id).reserve()
            if checkpoint["no_progress"] >= limits["no_progress_steps"]:
                observed = pipeline.observe(run_id)
                return pipeline.finish(run_id, "NO_PROGRESS", {"error_code": "NO_PROGRESS", "no_progress_steps": checkpoint["no_progress"], "due_frontier_count": len(observed["due_frontier"]), "remaining_obligations": observed["obligations"], "recent_result_codes": [o["result_code"] for o in observed["recent_observations"]]})
            pending = pipeline.state.one("SELECT decision FROM acquisition_actions WHERE run_id=? AND status!='DONE' ORDER BY created_at LIMIT 1", (run_id,))
            if pending:
                decision = AcquisitionDecision.model_validate_json(pending["decision"])
                draft = None
            else:
                if controller is None:
                    controller = OpenRouterController(pipeline)
                draft, call_id = controller.decide(run_id)
                revision = len(pipeline.state.rows("SELECT plan_id FROM acquisition_plans WHERE run_id=?", (run_id,))) + 1
                source = pipeline.locked_source(run_id)
                plan = AcquisitionPlan(plan_id="plan_" + call_id, agent_run_id=run_id, plan_revision=revision, source_policy_hash=digest(source.policy.model_dump()), objective=draft.objective, discovery_channels=draft.discovery_channels, priority_groups=draft.priority_groups, completion_checks=draft.completion_checks)
                pipeline.state.db.execute("INSERT OR IGNORE INTO acquisition_plans VALUES(?,?,?,?)", (plan.plan_id, run_id, revision, canonical(plan.model_dump()).decode()))
                decision = pipeline.make_decision(run_id, draft.action.model_dump())
                decision.decision_id, decision.plan_revision = call_id, revision
                decision.reason_code, decision.decision_summary, decision.expected_postcondition = draft.reason_code, draft.decision_summary, draft.expected_postcondition
                if run["variant"] == "ACQ-B1":
                    checkpoint["fixed_actions"] = [a.model_dump() for a in (draft.initial_actions or [draft.action])]
                    checkpoint["fixed_index"] = 0
                    pipeline.save_checkpoint(run_id, checkpoint)
            if run["variant"] == "ACQ-B1":
                return run_fixed_plan(pipeline, run_id)
            before_progress = progress_signature(pipeline, run_id)
            observation = pipeline.execute(decision)
            checkpoint = pipeline.checkpoint(run_id)
            changes = observation.measured_changes
            progress = progress_signature(pipeline, run_id) != before_progress
            checkpoint["no_progress"] = 0 if progress else checkpoint["no_progress"] + 1
            pipeline.save_checkpoint(run_id, checkpoint)
            if terminal := changes.get("verified_terminal_status"):
                return pipeline.finish(run_id, terminal)
    except AcquisitionError as exc:
        if exc.code == "BUDGET_EXHAUSTED":
            return pipeline.finish(run_id, "BUDGET_EXHAUSTED", {"error_code": exc.code, "error_details": exc.details})
        refs = [exc.details["response_uri"]] if exc.details.get("response_uri") else []
        pipeline.review(pipeline.run(run_id)["source_id"], run_id, exc.code, refs)
        # A prior validated static plan may be resumed explicitly as a degraded run;
        # never manufacture a new plan when the model is unavailable.
        result = {"error_code": exc.code, "error_details": exc.details}
        if exc.code in {"INVALID_MODEL_ACTION", "MODEL_SCHEMA_INVALID", "MODEL_OUTPUT_TRUNCATED", "MODEL_RESPONSE_INVALID_JSON"}:
            result["controller_available"] = True
        elif exc.code in {"CONTROLLER_UNAVAILABLE", "MODEL_CALL_UNCERTAIN", "OPENROUTER_API_KEY_REQUIRED"} or exc.code.startswith("OPENROUTER_"):
            result["controller_available"] = False
        return pipeline.finish(run_id, "REVIEW_REQUIRED", result)
    finally:
        if owned and controller:
            controller.close()
    return pipeline.run(run_id)


def progress_signature(pipeline, run_id):
    run = pipeline.run(run_id)
    checkpoint = pipeline.checkpoint(run_id)
    return digest({"processed": checkpoint["processed_frontier"], "artifacts": checkpoint["artifact_refs"], "urls": checkpoint["observed_urls"], "obligations": checkpoint["obligations"], "adapter": run["adapter_id"], "frontier": pipeline.state.rows("SELECT normalized_url,status FROM url_frontier WHERE source_id=? ORDER BY normalized_url", (run["source_id"],)), "candidates": pipeline.state.rows("SELECT adapter_id,status FROM source_adapter_versions WHERE source_id=? ORDER BY adapter_id", (run["source_id"],))})


def run_fixed_plan(pipeline, run_id):
    checkpoint = pipeline.checkpoint(run_id)
    for index in range(checkpoint.get("fixed_index", 0), len(checkpoint.get("fixed_actions", []))):
        action = checkpoint["fixed_actions"][index]
        decision = pipeline.make_decision(run_id, action, identity="fixed:" + str(index))
        observation = pipeline.execute(decision)
        checkpoint = pipeline.checkpoint(run_id)
        checkpoint["fixed_index"] = index + 1
        pipeline.save_checkpoint(run_id, checkpoint)
        if terminal := observation.measured_changes.get("verified_terminal_status"):
            return pipeline.finish(run_id, terminal)
    observed = pipeline.observe(run_id)
    return pipeline.finish(run_id, "REVIEW_REQUIRED" if observed["obligations"] or observed["due_frontier"] or observed["reviews"] else "COMPLETED_SCOPE")
