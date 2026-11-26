"""Worker fencing and durable review transitions shared by baseline services."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import json

from medevolve.ingestion.models import canonical, digest, uid
from .errors import ExtractionError
from .models import ExtractionProblem


@dataclass(frozen=True)
class Lease:
    run_id: str
    owner: str
    token: int


class ExecutionStore:
    def __init__(self, repository, *, lease_seconds=180):
        # The lease is renewed before every model call, so it must outlive the longest single call.
        self.repository, self.lease_seconds = repository, lease_seconds
        self.state, self.artifacts, self.clock = repository.state, repository.artifacts, repository.clock

    def acquire(self, run_id):
        with self.state.transaction():
            run = self.repository.run(run_id)
            if run["status"] not in {"PLANNED", "RUNNING", "RETRY_WAIT"}:
                raise ExtractionError("RUN_NOT_EXECUTABLE", details={"status": run["status"]})
            now = self.clock()
            if run["lease_owner"] and run["lease_until"] and run["lease_until"] > now:
                raise ExtractionError("WORKER_LEASE_BUSY")
            lease = Lease(run_id, uid("worker"), run["fencing_token"] + 1)
            until = (datetime.fromisoformat(now) + timedelta(seconds=self.lease_seconds)).isoformat()
            self.state.db.execute("UPDATE extraction_runs SET status='RUNNING',lease_owner=?,lease_until=?,fencing_token=?,checkpoint=json_set(checkpoint,'$.phase','RUNNING') WHERE run_id=?", (lease.owner, until, lease.token, run_id))
            return lease

    def assert_current(self, lease):
        run = self.repository.run(lease.run_id)
        if run["status"] in {"COMPLETED", "FAILED"} or run["lease_owner"] != lease.owner or run["fencing_token"] != lease.token or not run["lease_until"] or run["lease_until"] <= self.clock():
            raise ExtractionError("WORKER_LEASE_STALE")
        return run

    def renew(self, lease):
        with self.state.transaction():
            self.assert_current(lease)
            until = (datetime.fromisoformat(self.clock()) + timedelta(seconds=self.lease_seconds)).isoformat()
            self.state.db.execute("UPDATE extraction_runs SET lease_until=? WHERE run_id=?", (until, lease.run_id))

    def release(self, lease):
        with self.state.transaction():
            self.state.db.execute("UPDATE extraction_runs SET lease_owner=NULL,lease_until=NULL WHERE run_id=? AND lease_owner=? AND fencing_token=?", (lease.run_id, lease.owner, lease.token))

    def await_review(self, lease):
        """The run waits for open review tasks raised earlier (no new problem in this pass)."""
        with self.state.transaction():
            if self.repository.run(lease.run_id)["status"] != "RUNNING":
                return  # this pass already set REVIEW_REQUIRED / FAILED
            self.assert_current(lease)
            self.state.db.execute("UPDATE extraction_runs SET status='REVIEW_REQUIRED',checkpoint=json_set(checkpoint,'$.phase','REVIEW_REQUIRED') WHERE run_id=?", (lease.run_id,))

    def problem(self, lease, code, *, unit_id=None, failed=False):
        checkpoint = {}
        if unit_id:
            row = self.state.one("SELECT checkpoint FROM extraction_units WHERE run_id=? AND unit_id=?", (lease.run_id, unit_id))
            checkpoint = json.loads(row["checkpoint"]) if row else {}
        adaptive = checkpoint.get("adaptive", {})
        revision = self.state.one("SELECT COUNT(*) AS n FROM extraction_review_decisions d JOIN extraction_review_tasks t ON t.task_id=d.task_id WHERE t.run_id=?", (lease.run_id,))["n"]
        report = self.artifacts.json({"extraction_run_id": lease.run_id, "unit_id": unit_id, "code": code, "candidate_uri": adaptive.get("draft_uri") or checkpoint.get("review_draft_uri"), "context_uri": adaptive.get("effective_uri"), "review_generation": revision})
        task_id = "ext_review_" + digest([lease.run_id, unit_id, code, report])[:32]
        with self.state.transaction():
            run = self.assert_current(lease)
            status = "FAILED" if failed else "REVIEW_REQUIRED"
            self.state.db.execute("UPDATE extraction_runs SET status=?,checkpoint=json_set(checkpoint,'$.stop_reason',?,'$.phase',?) WHERE run_id=?", (status, code, status, lease.run_id))
            if unit_id:
                self.state.db.execute("UPDATE extraction_units SET disposition=?,checkpoint=json_set(checkpoint,'$.error_code',?) WHERE run_id=? AND unit_id=?", ("FAILED" if failed else "REVIEW_REQUIRED", code, lease.run_id, unit_id))
            self.state.db.execute("INSERT OR IGNORE INTO extraction_review_tasks(task_id,run_id,reason,report_uri,created_at) VALUES(?,?,?,?,?)", (task_id, lease.run_id, code, report, self.clock()))
            event = ExtractionProblem(event_type="extraction.failed" if failed else "extraction.review.requested", event_id="evt_" + digest([task_id, status])[:32], extraction_run_id=lease.run_id, document_version_id=run["document_version_id"], unit_ids=[unit_id] if unit_id else [], reason_code=code, report_uri=report, created_at=self.clock())
            self.state.db.execute("INSERT OR IGNORE INTO outbox_events(event_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,?,?,?)", (event.event_id, event.event_type, lease.run_id, canonical(event.model_dump()).decode(), self.clock()))
            self.state.audit("extraction", code, details={"extraction_run_id": lease.run_id, "unit_id": unit_id, "report_uri": report})
