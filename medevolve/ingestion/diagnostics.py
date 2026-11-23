"""Read-only setup checks. Never prints a key or submits a paid generation."""
import os

import httpx

from .config import load_experiment
from .models import utcnow


def check_setup(config_path):
    report = {"checked_at": utcnow(), "paid_generations": 0, "errors": [], "warnings": []}
    try:
        config = load_experiment(config_path)
        llm = config.llm
        if llm is None:
            raise ValueError("MODEL_CONFIGURATION_REQUIRED")
        report["model"] = llm.model
        report["provider"] = llm.provider
        with httpx.Client(base_url="https://openrouter.ai/api/v1", timeout=30, trust_env=False) as client:
            response = client.get("/models/" + llm.model + "/endpoints")
            response.raise_for_status()
            model = response.json()["data"]
            endpoints = [e for e in model["endpoints"] if llm.provider.lower() in {e.get("tag", "").lower(), e.get("provider_name", "").lower()}]
            if len(endpoints) != 1:
                report["errors"].append("EXACT_PROVIDER_ENDPOINT_REQUIRED")
            else:
                endpoint = endpoints[0]
                report["endpoint"] = endpoint
                if "tools" not in endpoint.get("supported_parameters", []):
                    report["errors"].append("MODEL_TOOL_CALLING_UNSUPPORTED")
                supported = endpoint.get("supports_tool_choice", {})
                if supported.get(llm.tool_choice_mode) is False:
                    report["errors"].append("TOOL_CHOICE_UNSUPPORTED")
                if llm.send_parallel_tool_calls and "parallel_tool_calls" not in endpoint.get("supported_parameters", []):
                    report["warnings"].append("PARALLEL_TOOL_CALLS_PARAMETER_NOT_DECLARED")
                for label, field, configured in [("input", "prompt", llm.input_price_per_million), ("output", "completion", llm.output_price_per_million)]:
                    price = float(endpoint["pricing"][field]) * 1_000_000
                    report[label + "_observed_price_per_million"] = price
                    if configured < price:
                        report["errors"].append(label.upper() + "_PRICE_CEILING_TOO_LOW")
            if llm.reasoning_enabled is not None:
                models_response = client.get("/models")
                models_response.raise_for_status()
                details = next((m for m in models_response.json().get("data", []) if m.get("id") == llm.model), {})
                report["reasoning_enabled"] = llm.reasoning_enabled
                report["model_reasoning"] = details.get("reasoning", {})
                if "reasoning" not in details.get("supported_parameters", []):
                    report["errors"].append("MODEL_REASONING_CONFIG_UNSUPPORTED")
                elif llm.reasoning_enabled is False and details.get("reasoning", {}).get("mandatory"):
                    report["errors"].append("MODEL_REASONING_REQUIRED")
            key = os.environ.get("OPENROUTER_API_KEY")
            report["api_key_visible"] = bool(key)
            if key:
                auth = client.get("/key", headers={"Authorization": "Bearer " + key})
                report["auth_http_status"] = auth.status_code
                if auth.status_code != 200:
                    report["errors"].append("API_KEY_AUTHENTICATION_FAILED")
            else:
                report["errors"].append("OPENROUTER_API_KEY_NOT_VISIBLE_IN_THIS_PROCESS")
    except (ValueError, KeyError, httpx.HTTPError) as exc:
        report["errors"].append(type(exc).__name__ + ": " + str(exc))
    report["ready"] = not report["errors"]
    return report
