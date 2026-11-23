"""Revision-checked review decisions; published results are never edited."""
import json

from pydantic import Field, model_validator
from typing import Literal

from medevolve.ingestion.models import Contract, canonical, digest, uid
from .errors import ExtractionError
from .models import ExtractionDraft, ExtractionProblem, ExtractionUnit, Hash
from .context import context_options
from .intake import verify_input


class ReviewDecision(Contract):
    expected_revision: int = Field(ge=1)
    reviewed_artifact_hash: Hash
    decision: Literal["RETRY_WITH_CONTEXT", "CORRECT_EXTRACTION", "REJECT", "REQUEST_UPSTREAM_FIX"]
    actor: str = Field(default="operator", min_length=1, max_length=80)
    reason: str = Field(min_length=1, max_length=500)
    draft: ExtractionDraft | None = None
    context_kind: Literal["PREVIOUS_PARAGRAPH", "NEXT_PARAGRAPH", "HEADING", "TABLE_CONTEXT"] | None = None
    block_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def payload(self):
        if (self.decision == "CORRECT_EXTRACTION") != (self.draft is not None):
            raise ValueError("REVIEW_DRAFT_REQUIRED")
        if self.decision == "RETRY_WITH_CONTEXT" and (not self.context_kind or not self.block_ids):
            raise ValueError("REVIEW_CONTEXT_REQUIRED")
        return self


def task_view(repository, task_id, profile=None):
    row = repository.state.one("SELECT * FROM extraction_review_tasks WHERE task_id=?", (task_id,))
    if not row:
        raise ExtractionError("REVIEW_TASK_NOT_FOUND")
    report = repository.artifacts.load(row["report_uri"])
    row["report"] = report
    row["reviewed_artifact_hash"] = digest(repository.artifacts.read(row["report_uri"]))
    unit_id = report.get("unit_id")
    if unit_id:
        unit = repository.state.one("SELECT payload,checkpoint FROM extraction_units WHERE unit_id=? AND run_id=?", (unit_id, row["run_id"]))
        if unit:
            checkpoint = json.loads(unit["checkpoint"])
            adaptive = checkpoint.get("adaptive", {})
            if adaptive.get("draft_uri"):
                row["draft"] = repository.artifacts.load(adaptive["draft_uri"])
            elif checkpoint.get("review_draft_uri"):
                row["draft"] = repository.artifacts.load(checkpoint["review_draft_uri"])
            row["unit_id"] = unit_id
            if profile:
                run = repository.run(row["run_id"])
                verified = verify_input(repository.state, repository.artifacts, json.loads(run["input_snapshot"])["event"], profile, require_provider=False)
                effective = ExtractionUnit.model_validate(repository.artifacts.load(adaptive["effective_uri"])) if adaptive.get("effective_uri") else ExtractionUnit.model_validate_json(unit["payload"])
                row["context_options"] = context_options(verified, effective)
    return row


def decide(repository, task_id, decision):
    state, artifacts = repository.state, repository.artifacts
    task = task_view(repository, task_id)
    candidate_uri = artifacts.json(decision.draft.model_dump()) if decision.draft else None
    with state.transaction():
        current = state.one("SELECT * FROM extraction_review_tasks WHERE task_id=?", (task_id,))
        run = repository.run(task["run_id"])
        if current["revision"] != decision.expected_revision or current["status"] != "OPEN" or task["reviewed_artifact_hash"] != decision.reviewed_artifact_hash:
            raise ExtractionError("REVIEW_REVISION_CONFLICT")
        if state.one("SELECT run_id FROM extraction_results WHERE run_id=?", (run["run_id"],)):
            raise ExtractionError("PUBLISHED_RESULT_REQUIRES_REPROCESS")
        if run["lease_owner"] and run["lease_until"] and run["lease_until"] > repository.clock():
            raise ExtractionError("REVIEW_WORKER_BUSY")
        unit_id = task.get("unit_id")
        if not unit_id and decision.decision in {"CORRECT_EXTRACTION", "RETRY_WITH_CONTEXT"}:
            raise ExtractionError("UPSTREAM_REPROCESS_REQUIRED")
        if decision.decision in {"RETRY_WITH_CONTEXT", "CORRECT_EXTRACTION"} and run["deadline"] <= repository.clock():
            raise ExtractionError("DEADLINE_EXCEEDED")
        if decision.decision == "CORRECT_EXTRACTION":
            attempt = uid("ext_call")
            body = {"task_id": task_id, "revision": current["revision"], "actor": decision.actor, "candidate_uri": candidate_uri}
            request_uri = artifacts.json(body)
            response_uri = artifacts.json({"test_double": True, "human_review": True, "candidate_uri": candidate_uri, "actor": decision.actor})
            number = state.one("SELECT COALESCE(MAX(attempt_no),0)+1 AS n FROM extraction_attempts WHERE unit_id=?", (unit_id,))["n"]
            state.db.execute("INSERT INTO extraction_attempts(attempt_id,run_id,unit_id,attempt_no,request_hash,request_uri,response_uri,status,reserved_tokens,reserved_cost,created_at,kind,accounting_status) VALUES(?,?,?,?,?,?,?,'VALIDATED',0,0,?,'REVIEW','SETTLED')", (attempt, run["run_id"], unit_id, number, digest(body), request_uri, response_uri, repository.clock()))
            update = {"draft_uri": candidate_uri, "draft_id": attempt}
        elif decision.decision == "RETRY_WITH_CONTEXT":
            update = {"context_kind": decision.context_kind, "block_ids": decision.block_ids}
        else:
            update = None
        if update is not None:
            state.db.execute("DELETE FROM extraction_unit_outputs WHERE run_id=? AND unit_id=?", (run["run_id"], unit_id))
            state.db.execute("UPDATE extraction_units SET disposition='PENDING',checkpoint=json_remove(json_set(checkpoint,'$.review_input',json(?)),'$.error_code') WHERE unit_id=?", (canonical(update).decode(), unit_id))
            state.db.execute("UPDATE extraction_runs SET status='PLANNED',lease_owner=NULL,lease_until=NULL,fencing_token=fencing_token+1,checkpoint=json_remove(checkpoint,'$.stop_reason') WHERE run_id=?", (run["run_id"],))
        else:
            target = "BLOCKED_UPSTREAM" if decision.decision == "REQUEST_UPSTREAM_FIX" else "FAILED"
            state.db.execute("UPDATE extraction_units SET disposition=? WHERE unit_id=?", (target, unit_id))
            state.db.execute("UPDATE extraction_runs SET status=?,checkpoint=json_set(checkpoint,'$.stop_reason',?) WHERE run_id=?", (target, decision.decision, run["run_id"]))
            if decision.decision == "REJECT":
                report_uri = artifacts.json({"task_id": task_id, "revision": current["revision"], "reason": decision.reason, "actor": decision.actor})
                event = ExtractionProblem(event_type="extraction.failed", event_id="evt_" + digest([task_id, current["revision"], "REJECT"])[:32], extraction_run_id=run["run_id"], document_version_id=run["document_version_id"], unit_ids=[unit_id] if unit_id else [], reason_code="REVIEW_REJECTED", report_uri=report_uri, created_at=repository.clock())
                state.db.execute("INSERT INTO outbox_events(event_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,?,?,?)", (event.event_id, event.event_type, run["run_id"], canonical(event.model_dump()).decode(), event.created_at))
            if decision.decision == "REQUEST_UPSTREAM_FIX":
                event = json.loads(run["input_snapshot"])["event"]
                upstream = uid("review")
                state.db.execute("INSERT INTO acquisition_review_tasks(task_id,source_id,reason,refs,created_at) VALUES(?,?,?,?,?)", (upstream, event["source_id"], decision.reason, canonical([task["report_uri"], event["acquisition_manifest_uri"]]).decode(), repository.clock()))
                state.event("acquisition.review.requested", upstream, {"task_id": upstream, "source_id": event["source_id"], "run_id": None, "extraction_run_id": run["run_id"], "reason": decision.reason, "artifact_refs": [task["report_uri"], event["acquisition_manifest_uri"]]})
        state.db.execute("INSERT INTO extraction_review_decisions(task_id,revision,actor,decision,reason,candidate_uri,created_at) VALUES(?,?,?,?,?,?,?)", (task_id, current["revision"], decision.actor, decision.decision, decision.reason, candidate_uri, repository.clock()))
        state.db.execute("UPDATE extraction_review_tasks SET status='RESOLVED',revision=revision+1,decision=? WHERE task_id=? AND revision=?", (decision.decision, task_id, decision.expected_revision))
        state.audit(decision.actor, "EXTRACTION_REVIEW_DECIDED", details={"task_id": task_id, "revision": current["revision"], "decision": decision.decision, "candidate_uri": candidate_uri})
    return task_view(repository, task_id)
