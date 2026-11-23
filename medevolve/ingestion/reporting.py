from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .models import AcquisitionDecision, ToolObservation, digest
from .handoff import verify_run
from .network import AcquisitionError
from .storage import atomic_json


def run_report(pipeline, run_id):
    state = pipeline.state
    run = pipeline.run(run_id)
    fetches = state.rows("SELECT status,result_code FROM source_fetches WHERE run_id=?", (run_id,))
    actions = state.rows("SELECT action_id,status,observation FROM acquisition_actions WHERE run_id=?", (run_id,))
    created = state.rows("SELECT dv.* FROM document_versions dv JOIN document_observations o ON o.document_version_id=dv.document_version_id JOIN source_fetches f ON f.fetch_id=o.fetch_id WHERE f.run_id=?", (run_id,))
    observations = [json.loads(a["observation"]) for a in actions if a["observation"]]
    calls = state.rows("SELECT response_uri FROM model_calls WHERE run_id=? AND status='RESPONDED'", (run_id,))
    real_model_observed = any(not pipeline.artifacts.load(call["response_uri"]).get("test_double", True) for call in calls)
    result = json.loads(run["result"])
    return {"run_id": run_id, "source_id": run["source_id"], "mode": run["mode"], "variant": run["variant"], "status": run["status"], "started_at": run["started_at"], "finished_at": run["finished_at"], "config_hash": run["config_hash"], "budget": json.loads(run["budget"]), "checkpoint": json.loads(run["checkpoint"]), "http_statuses": dict(Counter(str(f["status"]) for f in fetches)), "tool_result_codes": dict(Counter(o["result_code"] for o in observations)), "document_versions_observed": len({v["document_version_id"] for v in created}), "reviews": state.rows("SELECT * FROM acquisition_review_tasks WHERE run_id=?", (run_id,)), "real_model_observed": real_model_observed, "agentic_success": run["variant"] == "ACQ-Full" and run["status"] == "COMPLETED_SCOPE" and real_model_observed and bool(observations) and result.get("execution_mode") != "DEGRADED_DETERMINISTIC", "result": result}


def export_run(pipeline, run_id, destination):
    target = Path(destination)
    verified = verify_run(pipeline, run_id)
    report = run_report(pipeline, run_id)
    versions = pipeline.state.rows("SELECT DISTINCT dv.document_version_id,dv.document_id FROM document_versions dv JOIN document_observations o ON dv.document_version_id=o.document_version_id JOIN source_fetches f ON f.fetch_id=o.fetch_id WHERE f.run_id=?", (run_id,))
    version_ids = {v["document_version_id"] for v in versions}
    document_ids = {v["document_id"] for v in versions}
    events = [json.loads(row["payload"]) for row in pipeline.state.rows("SELECT * FROM outbox_events ORDER BY created_at,event_id") if row["aggregate_id"] in version_ids | document_ids or json.loads(row["payload"]).get("run_id") == run_id]
    chunks = [json.loads(row["payload"]) for row in pipeline.state.rows("SELECT document_version_id,payload FROM document_chunks ORDER BY document_version_id,chunk_id") if row["document_version_id"] in version_ids]
    for name, value in {"run": report, "events": events, "chunks": chunks, "handoff": {"schema_version": "1.0", "artifact_root": str(pipeline.artifacts.root), **verified}}.items():
        atomic_json(target / (name + ".json"), value)
    return report


def replay(pipeline, run_id):
    checks = []
    for row in pipeline.state.rows("SELECT * FROM acquisition_actions WHERE run_id=? ORDER BY created_at", (run_id,)):
        decision = AcquisitionDecision.model_validate_json(row["decision"])
        if not row["observation"]:
            checks.append({"action_id": row["action_id"], "status": "INTERRUPTED"})
            continue
        obs = ToolObservation.model_validate_json(row["observation"])
        expected = "action_" + digest([run_id, decision.decision_id])[:24]
        if obs.action_id != expected or row["action_id"] != expected:
            raise AcquisitionError("TRACE_IDENTITY_MISMATCH")
        pipeline.artifacts.read(obs.before_state_ref)
        pipeline.artifacts.read(obs.after_state_ref)
        for uri in obs.artifact_refs:
            pipeline.artifacts.read(uri)
        checks.append({"action_id": row["action_id"], "status": "VERIFIED"})
    return {"run_id": run_id, "trace_checks": checks, "handoff": verify_run(pipeline, run_id), "model_called": False, "complete": all(c["status"] == "VERIFIED" for c in checks)}
