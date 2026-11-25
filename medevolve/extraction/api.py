"""Local-only JSON API and evidence/review viewer, using a DB connection per request."""
from __future__ import annotations

import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import Field, ValidationError, model_validator

from medevolve.ingestion.models import Contract, canonical, digest
from medevolve.ingestion.storage import ArtifactStore, State
from .budget import PILOT_ID
from .errors import ExtractionError
from .intake import verify_input
from .repository import ExtractionRepository
from .review import ReviewDecision, decide, task_view


class ExtractRequest(Contract):
    profile_id: str
    mode: Literal["RUN", "REPROCESS"] = "RUN"
    variant: Literal["EXT-B1-DIRECT", "EXT-B2-FIXED", "EXT-FULL"] = "EXT-FULL"
    parent_run_id: str | None = None
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def parent(self):
        if self.mode == "REPROCESS" and (not self.parent_run_id or not self.reason):
            raise ValueError("REPROCESS_LINEAGE_REQUIRED")
        if self.mode == "RUN" and self.parent_run_id:
            raise ValueError("UNEXPECTED_PARENT_RUN")
        return self


def enqueue_request(repository, profile, version_id, key, body):
    if not key or len(key) > 200 or body.profile_id != profile.config.profile_id:
        raise ExtractionError("INVALID_REQUEST")
    payload_hash = digest({"version_id": version_id, "body": body.model_dump()})
    with repository.state.transaction():
        old = repository.state.one("SELECT * FROM extraction_api_requests WHERE idempotency_key=?", (key,))
        if old:
            if old["body_hash"] != payload_hash:
                raise ExtractionError("IDEMPOTENCY_KEY_CONFLICT")
            run_id = old["run_id"]
        else:
            row = repository.state.one("SELECT payload FROM document_versions WHERE document_version_id=?", (version_id,))
            if not row:
                raise ExtractionError("DOCUMENT_VERSION_NOT_FOUND")
            generation = 0
            if body.mode == "REPROCESS":
                parent = repository.run(body.parent_run_id)
                if parent["document_version_id"] != version_id:
                    raise ExtractionError("REPROCESS_LINEAGE_INVALID")
                generation = repository.state.one("SELECT MAX(generation)+1 AS n FROM extraction_runs WHERE document_version_id=?", (version_id,))["n"]
            run = repository._enqueue(json.loads(row["payload"]), profile, body.variant, generation, body.parent_run_id)
            run_id = run["run_id"]
            if body.reason:
                repository.state.db.execute("UPDATE extraction_runs SET checkpoint=json_set(checkpoint,'$.reprocess_reason',?) WHERE run_id=?", (body.reason, run_id))
            repository.state.db.execute("INSERT INTO extraction_api_requests VALUES(?,?,?,?)", (key, payload_hash, run_id, repository.clock()))
        return {"run_id": run_id, "status_url": f"/v1/extraction-runs/{run_id}"}


def run_view(repository, run_id):
    run = repository.run(run_id)
    return {"run_id": run_id, "status": run["status"], "document_version_id": run["document_version_id"], "variant": run["variant"], "profile_hash": run["profile_hash"], "coverage": repository.state.rows("SELECT disposition,COUNT(*) AS count FROM extraction_units WHERE run_id=? AND is_split_parent=0 GROUP BY disposition", (run_id,)), "budget": json.loads(run["budget"]), "checkpoint": json.loads(run["checkpoint"]), "reviews": repository.state.rows("SELECT task_id,reason,status,revision FROM extraction_review_tasks WHERE run_id=? ORDER BY created_at,task_id", (run_id,)), "pilot_budget": repository.state.one("SELECT * FROM extraction_pilot_budgets WHERE pilot_id=COALESCE((SELECT pilot_id FROM extraction_attempts WHERE run_id=? AND pilot_id IS NOT NULL ORDER BY created_at DESC LIMIT 1),?)", (run_id, PILOT_ID))}


def source_view(repository, profile, run_id):
    run = repository.run(run_id)
    verified = verify_input(repository.state, repository.artifacts, json.loads(run["input_snapshot"])["event"], profile, require_provider=False)
    return {"document_version_id": verified.event.document_version_id, "text": verified.parsed.text, "blocks": [b.model_dump() for b in verified.parsed.blocks], "units": [json.loads(r["payload"]) for r in repository.units(run_id)], "current_source": repository.state.one("SELECT d.current_version_id,d.removed_at FROM documents d JOIN document_versions v ON v.document_id=d.document_id WHERE v.document_version_id=?", (run["document_version_id"],))}


def make_server(config, profile, *, host="127.0.0.1", port=8002):
    if host not in {"127.0.0.1", "localhost"}:
        raise ExtractionError("LOCAL_BIND_REQUIRED")
    initial = State(config.state_db)
    initial.close()
    artifacts = ArtifactStore(config.artifact_root)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body, content_type="application/json; charset=utf-8", *, download=False):
            data = body if isinstance(body, bytes) else canonical(body)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            if download:
                self.send_header("Content-Disposition", 'attachment; filename="source-artifact"')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.dispatch(False)

        def do_POST(self):
            self.dispatch(True)

        def dispatch(self, write):
            state = None
            try:
                accepted_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
                host_header = self.headers.get("Host", "")
                if host_header not in accepted_hosts:
                    return self.reply(403, {"error": "HOST_DENIED"})
                if write and (self.headers.get("X-MedEvolve-Local") != "1" or self.headers.get("Origin", "http://" + host_header) != "http://" + host_header):
                    return self.reply(403, {"error": "ORIGIN_DENIED"})
                parsed = urlsplit(self.path)
                parts = [unquote(p) for p in parsed.path.split("/") if p]
                query = parse_qs(parsed.query)
                if not write and not parts:
                    return self.reply(200, (Path(__file__).parent / "ui/viewer.html").read_bytes(), "text/html; charset=utf-8")
                body = None
                if write:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1048576:
                        return self.reply(422, {"error": "REQUEST_BODY_INVALID"})
                    body = json.loads(self.rfile.read(length))
                state = State(config.state_db, read_only=not write)
                repository = ExtractionRepository(state, artifacts)
                if write and len(parts) == 4 and parts[:2] == ["v1", "document-versions"] and parts[3] == "extract":
                    request = ExtractRequest.model_validate(body)
                    return self.reply(202, enqueue_request(repository, profile, parts[2], self.headers.get("Idempotency-Key"), request))
                if write and len(parts) == 4 and parts[:2] == ["v1", "extraction-review-tasks"] and parts[3] == "decision":
                    return self.reply(200, decide(repository, parts[2], ReviewDecision.model_validate(body), profile))
                if write:
                    return self.reply(404, {"error": "NOT_FOUND"})
                with state.transaction():
                    if parts == ["v1", "extraction-runs"]:
                        return self.reply(200, {"runs": state.rows("SELECT run_id,status,variant,document_version_id,created_at FROM extraction_runs ORDER BY created_at DESC,run_id LIMIT 200")})
                    if len(parts) >= 3 and parts[:2] == ["v1", "extraction-runs"]:
                        run_id = parts[2]
                        repository.run(run_id)
                        if len(parts) == 3:
                            return self.reply(200, run_view(repository, run_id))
                        if len(parts) == 4 and parts[3] == "result":
                            stored = state.one("SELECT * FROM extraction_results WHERE run_id=?", (run_id,))
                            return self.reply(200, artifacts.read(stored["result_uri"])) if stored else self.reply(202, {"status": repository.run(run_id)["status"]})
                        if len(parts) == 4 and parts[3] == "trace":
                            return self.reply(200, {"attempts": state.rows("SELECT attempt_id,unit_id,kind,status,error_code,request_uri,response_uri,usage FROM extraction_attempts WHERE run_id=? ORDER BY created_at,attempt_id", (run_id,)), "actions": state.rows("SELECT * FROM extraction_actions WHERE run_id=? ORDER BY created_at,action_id", (run_id,))})
                        if len(parts) == 4 and parts[3] == "source":
                            return self.reply(200, source_view(repository, profile, run_id))
                    if len(parts) == 3 and parts[:2] == ["v1", "evidence-spans"]:
                        row = state.one("SELECT payload FROM evidence_spans WHERE evidence_id=?", (parts[2],))
                        return self.reply(200, json.loads(row["payload"])) if row else self.reply(404, {"error": "EVIDENCE_NOT_FOUND"})
                    if len(parts) == 3 and parts[:2] == ["v1", "extraction-review-tasks"]:
                        return self.reply(200, task_view(repository, parts[2], profile))
                    if len(parts) == 3 and parts[:2] == ["v1", "artifacts"]:
                        run = repository.run(query.get("run_id", [""])[0])
                        event = json.loads(run["input_snapshot"])["event"]
                        manifest = artifacts.load(event["acquisition_manifest_uri"])
                        uri = "artifact://sha256/" + parts[2]
                        if uri not in {event["raw_object_uri"], *manifest["component_artifacts"]}:
                            raise ExtractionError("ARTIFACT_SCOPE_DENIED")
                        return self.reply(200, artifacts.read(uri), "application/octet-stream", download=True)
                return self.reply(404, {"error": "NOT_FOUND"})
            except ExtractionError as exc:
                conflict = {"IDEMPOTENCY_KEY_CONFLICT", "REVIEW_REVISION_CONFLICT", "REVIEW_WORKER_BUSY", "PUBLISHED_RESULT_REQUIRES_REPROCESS"}
                status = 409 if exc.code in conflict else 404 if exc.code.endswith("NOT_FOUND") else 403 if exc.code.endswith("DENIED") else 422
                return self.reply(status, {"error": exc.code, **({"details": exc.details} if exc.details else {})})
            except (ValidationError, ValueError, TypeError):
                return self.reply(422, {"error": "INVALID_REQUEST"})
            except (OSError, sqlite3.Error):
                return self.reply(503, {"error": "ARTIFACT_OR_STORAGE_UNAVAILABLE"})
            finally:
                if state:
                    state.close()

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
