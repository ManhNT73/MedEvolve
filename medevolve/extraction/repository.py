"""Durable intake and staging. No inference or extraction completion happens here."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from pydantic import ValidationError

from medevolve.ingestion.models import DocumentRevisionEvent, DocumentSourceRemoved, DocumentVersionCreated, canonical, digest, utcnow
from .errors import ExtractionError
from .intake import verify_input
from .models import ExtractionProblem
from .units import build_units

CONSUMER = "module2.extraction"
VARIANTS = ("EXT-B1-DIRECT", "EXT-B2-FIXED", "EXT-FULL")


def profile_hash(profile, variant):
    if variant not in VARIANTS:
        raise ExtractionError("VARIANT_UNSUPPORTED")
    return digest({"profile_hash": profile.profile_hash, "variant": variant})


class ExtractionRepository:
    def __init__(self, state, artifacts, *, clock=utcnow):
        self.state, self.artifacts, self.clock = state, artifacts, clock

    def run(self, run_id):
        row = self.state.one("SELECT * FROM extraction_runs WHERE run_id=?", (run_id,))
        if row is None:
            raise ExtractionError("RUN_NOT_FOUND")
        return row

    def units(self, run_id):
        self.run(run_id)
        return self.state.rows("SELECT * FROM extraction_units WHERE run_id=? ORDER BY unit_id", (run_id,))

    def enqueue_version(self, version_id, profile, *, variant="EXT-FULL", generation=0, parent_run_id=None):
        row = self.state.one("SELECT payload FROM document_versions WHERE document_version_id=?", (version_id,))
        if row is None:
            raise ExtractionError("DOCUMENT_VERSION_NOT_FOUND")
        with self.state.transaction():
            return self._enqueue(json.loads(row["payload"]), profile, variant, generation, parent_run_id)

    def accept_event(self, event, profile, *, variant="EXT-FULL"):
        # Validate the envelope before using its IDs in SQL or acknowledging it.
        try:
            created = DocumentVersionCreated.model_validate(event)
        except ValidationError as exc:
            raise ExtractionError("INPUT_EVENT_INVALID") from exc
        payload = created.model_dump()
        event_hash = digest(payload)
        with self.state.transaction():
            old = self.state.one("SELECT * FROM extraction_inbox WHERE consumer=? AND event_id=?", (CONSUMER, created.event_id))
            if old:
                if old["event_hash"] != event_hash:
                    raise ExtractionError("EVENT_ID_CONFLICT")
                if old["run_id"] is None:
                    raise ExtractionError(old["error_code"] or "INPUT_EVENT_REJECTED")
                if self.run(old["run_id"])["status"] == "WAITING_INPUT":
                    return self._enqueue(payload, profile, variant, 0, None)
                return self.run(old["run_id"])
            stored = self.state.one("SELECT payload FROM outbox_events WHERE event_id=?", (created.event_id,))
            if stored is not None and digest(json.loads(stored["payload"])) != event_hash:
                raise ExtractionError("EVENT_ID_CONFLICT")
            run = self._enqueue(payload, profile, variant, 0, None)
            self.state.db.execute("INSERT INTO extraction_inbox(consumer,event_id,event_hash,payload,run_id,status,received_at) VALUES(?,?,?,?,?,'ACCEPTED',?)", (CONSUMER, created.event_id, event_hash, canonical(payload).decode(), run["run_id"], self.clock()))
            if stored is not None:
                self.state.db.execute("INSERT OR IGNORE INTO consumer_receipts VALUES(?,?,?)", (CONSUMER, created.event_id, self.clock()))
                self.state.db.execute("UPDATE outbox_events SET delivery_status='ACKED' WHERE event_id=?", (created.event_id,))
            return run

    def _enqueue(self, payload, profile, variant, generation, parent_run_id):
        if type(generation) is not int or generation < 0:
            raise ExtractionError("REPROCESS_GENERATION_INVALID")
        effective_hash = profile_hash(profile, variant)
        event = DocumentVersionCreated.model_validate(payload)
        stored = self.state.one("SELECT dv.payload,dv.manifest_uri,d.source_id FROM document_versions dv JOIN documents d ON d.document_id=dv.document_id WHERE document_version_id=?", (event.document_version_id,))
        if stored is None:
            raise ExtractionError("DOCUMENT_VERSION_NOT_FOUND")
        # A malformed delivery must not poison an existing version's logical run.
        authoritative = DocumentVersionCreated.model_validate_json(stored["payload"])
        if {k: v for k, v in authoritative.model_dump().items() if k != "event_id"} != {k: v for k, v in event.model_dump().items() if k != "event_id"}:
            raise ExtractionError("INPUT_VERSION_IDENTITY_MISMATCH")
        if parent_run_id is not None:
            parent = self.run(parent_run_id)
            if parent["document_version_id"] != event.document_version_id or generation <= parent["generation"]:
                raise ExtractionError("REPROCESS_LINEAGE_INVALID")
        error, verified = None, None
        try:
            verified = verify_input(self.state, self.artifacts, payload, profile)
            manifest_hash, chunks_hash, policy_hash = verified.manifest_hash, verified.chunk_manifest_hash, verified.source_policy_hash
        except ExtractionError as exc:
            error = exc
            manifest_hash = digest(stored["manifest_uri"])
            chunks_hash = digest(self.state.rows("SELECT payload FROM document_chunks WHERE document_version_id=? ORDER BY chunk_id", (event.document_version_id,)))
            policy = self.state.one("SELECT config_hash FROM sources WHERE source_id=?", (stored["source_id"],))
            policy_hash = policy["config_hash"]
        key = digest({"document_version_id": event.document_version_id, "input_manifest_hash": manifest_hash, "chunk_manifest_hash": chunks_hash, "source_policy_hash": policy_hash, "extraction_profile_hash": effective_hash, "reprocess_generation": generation})
        existing = self.state.one("SELECT * FROM extraction_runs WHERE run_key=?", (key,))
        if existing:
            return existing
        waiting = None
        if verified:
            waiting = self.state.one("SELECT * FROM extraction_runs WHERE document_version_id=? AND profile_hash=? AND source_policy_hash=? AND generation=? AND status='WAITING_INPUT' ORDER BY created_at LIMIT 1", (event.document_version_id, effective_hash, policy_hash, generation))
        run_id = "ext_" + key[:32]
        now = self.clock()
        deadline = (datetime.fromisoformat(now) + timedelta(seconds=profile.config.limits.run_deadline_seconds)).isoformat()
        status = "PLANNED" if error is None else "WAITING_INPUT" if error.code == "INPUT_CHUNKS_MISSING" else "REVIEW_REQUIRED" if error.code in {"PROFILE_ROUTE_DENIED", "LANGUAGE_UNSUPPORTED"} else "BLOCKED_UPSTREAM"
        snapshot = {"event": payload, "verified": error is None, "error_code": error.code if error else None}
        if verified:
            snapshot["chunk_ids"] = [c.chunk_id for c in verified.chunks]
        if waiting:
            run_id = waiting["run_id"]
            # No provider calls or usage exist before input verification. Preserve
            # the original deadline/budget and the receipt's stable job identity.
            self.state.db.execute("UPDATE extraction_runs SET run_key=?,input_manifest_hash=?,chunk_manifest_hash=?,input_snapshot=?,status='PLANNED' WHERE run_id=? AND status='WAITING_INPUT'", (key, manifest_hash, chunks_hash, canonical(snapshot).decode(), run_id))
            self.state.db.execute("UPDATE extraction_review_tasks SET status='RESOLVED',revision=revision+1,decision='Input chunks verified' WHERE run_id=? AND status='OPEN'", (run_id,))
        else:
            self.state.db.execute("INSERT INTO extraction_runs(run_id,run_key,document_version_id,profile_id,profile_hash,input_manifest_hash,chunk_manifest_hash,source_policy_hash,profile,input_snapshot,variant,generation,parent_run_id,status,created_at,deadline) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (run_id, key, event.document_version_id, profile.config.profile_id, effective_hash, manifest_hash, chunks_hash, policy_hash, canonical(profile.snapshot).decode(), canonical(snapshot).decode(), variant, generation, parent_run_id, status, now, deadline))
        if verified:
            packing = profile.config.unit_packing
            units = build_units(verified, run_id, pack_bytes=profile.config.limits.target_source_context_tokens if packing == "SECTION" else None)
            for unit in units:
                self.state.db.execute("INSERT INTO extraction_units(unit_id,run_id,unit_key,payload) VALUES(?,?,?,?)", (unit.unit_id, run_id, unit.unit_key, canonical(unit.model_dump()).decode()))
            checkpoint = {"required_units": len(units), "unit_ledger_hash": digest([u.model_dump() for u in sorted(units, key=lambda u: u.unit_id)]), "phase": "INPUT_VERIFIED"}
            self.state.db.execute("UPDATE extraction_runs SET checkpoint=? WHERE run_id=?", (canonical(checkpoint).decode(), run_id))
        else:
            self._input_problem(run_id, event, error.code, status, now)
        self.state.audit("extraction", "INPUT_ACCEPTED", source_id=stored["source_id"], details={"extraction_run_id": run_id, "status": status, "profile_hash": effective_hash})
        return self.run(run_id)

    def _input_problem(self, run_id, event, code, status, now):
        report_uri = self.artifacts.json({"gate": "G0_INPUT", "code": code, "document_version_id": event.document_version_id})
        task_id = "ext_review_" + digest([run_id, code])[:32]
        self.state.db.execute("INSERT INTO extraction_review_tasks(task_id,run_id,reason,report_uri,created_at) VALUES(?,?,?,?,?)", (task_id, run_id, code, report_uri, now))
        problem = ExtractionProblem(event_type="extraction.review.requested", event_id="evt_" + digest([task_id, "review"])[:32], extraction_run_id=run_id, document_version_id=event.document_version_id, unit_ids=[], reason_code=code, report_uri=report_uri, created_at=now)
        self.state.db.execute("INSERT INTO outbox_events(event_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,?,?,?)", (problem.event_id, problem.event_type, run_id, canonical(problem.model_dump()).decode(), now))
        if status in {"BLOCKED_UPSTREAM", "WAITING_INPUT"}:
            upstream_id = "acq_review_" + digest([run_id, code])[:32]
            self.state.db.execute("INSERT INTO acquisition_review_tasks(task_id,source_id,reason,refs,created_at) VALUES(?,?,?,?,?)", (upstream_id, event.source_id, "M2:" + code, canonical([report_uri, event.acquisition_manifest_uri]).decode(), now))
            self.state.event("acquisition.review.requested", upstream_id, {"task_id": upstream_id, "source_id": event.source_id, "run_id": None, "extraction_run_id": run_id, "reason": code, "artifact_refs": [report_uri, event.acquisition_manifest_uri]}, event_id="evt_" + digest([upstream_id, "review"])[:32])

    def consume_once(self, profile, *, limit=10, variant="EXT-FULL"):
        if not 1 <= limit <= 100:
            raise ExtractionError("INTAKE_LIMIT_INVALID")
        profile_hash(profile, variant)
        # Global delivery_status is not authoritative for a second consumer.
        rows = self.state.rows("SELECT o.* FROM outbox_events o WHERE o.event_type='document.version.created' AND NOT EXISTS (SELECT 1 FROM extraction_inbox i WHERE i.consumer=? AND i.event_id=o.event_id) ORDER BY o.created_at,o.event_id LIMIT ?", (CONSUMER, limit))
        accepted, rejected = [], []
        for row in rows:
            try:
                event = json.loads(row["payload"])
                if event.get("event_id") != row["event_id"]:
                    raise ExtractionError("EVENT_ID_CONFLICT")
                accepted.append(self.accept_event(event, profile, variant=variant)["run_id"])
            except (ExtractionError, ValueError, ValidationError) as exc:
                code = exc.code if isinstance(exc, ExtractionError) else "INPUT_EVENT_INVALID"
                with self.state.transaction():
                    self.state.db.execute("INSERT OR IGNORE INTO extraction_inbox(consumer,event_id,event_hash,payload,status,error_code,received_at) VALUES(?,?,?,?,'REJECTED',?,?)", (CONSUMER, row["event_id"], digest(row["payload"].encode()), row["payload"], code, self.clock()))
                rejected.append({"event_id": row["event_id"], "code": code})
        return {"accepted_run_ids": accepted, "rejected": rejected, "model_called": False}

    def consume_lifecycle_once(self, profile, *, limit=10, variant="EXT-FULL"):
        if not 1 <= limit <= 100:
            raise ExtractionError("INTAKE_LIMIT_INVALID")
        consumer = "module2.lifecycle"
        rows = self.state.rows("SELECT * FROM outbox_events o WHERE event_type IN ('document.version.superseded','document.current_version.changed','document.source_removed') AND NOT EXISTS(SELECT 1 FROM extraction_inbox i WHERE i.consumer=? AND i.event_id=o.event_id) ORDER BY created_at,event_id LIMIT ?", (consumer, limit))
        processed = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
                event = DocumentSourceRemoved.model_validate(payload) if row["event_type"] == "document.source_removed" else DocumentRevisionEvent.model_validate(payload)
                if event.event_id != row["event_id"]:
                    raise ExtractionError("EVENT_ID_CONFLICT")
                with self.state.transaction():
                    if self.state.one("SELECT event_id FROM extraction_inbox WHERE consumer=? AND event_id=?", (consumer, event.event_id)):
                        continue
                    document = self.state.one("SELECT source_id FROM documents WHERE document_id=?", (event.document_id,))
                    if not document or document["source_id"] != event.source_id:
                        raise ExtractionError("INPUT_VERSION_IDENTITY_MISMATCH")
                    if isinstance(event, DocumentRevisionEvent):
                        previous = self.state.one("SELECT document_id FROM document_versions WHERE document_version_id=?", (event.previous_document_version_id,))
                        if not previous or previous["document_id"] != event.document_id:
                            raise ExtractionError("INPUT_VERSION_IDENTITY_MISMATCH")
                    if event.document_version_id:
                        version = self.state.one("SELECT document_id,payload FROM document_versions WHERE document_version_id=?", (event.document_version_id,))
                        if not version or version["document_id"] != event.document_id:
                            raise ExtractionError("INPUT_VERSION_IDENTITY_MISMATCH")
                        if row["event_type"] != "document.source_removed":
                            self._enqueue(json.loads(version["payload"]), profile, variant, 0, None)
                    self.state.db.execute("INSERT INTO extraction_inbox(consumer,event_id,event_hash,payload,status,received_at) VALUES(?,?,?,?,'ACCEPTED',?)", (consumer, event.event_id, digest(payload), canonical(payload).decode(), self.clock()))
                    self.state.db.execute("INSERT OR IGNORE INTO consumer_receipts VALUES(?,?,?)", (consumer, event.event_id, self.clock()))
                    self.state.audit("extraction", "SOURCE_LIFECYCLE_RECORDED", source_id=event.source_id, details={"event_id": event.event_id, "event_type": event.event_type})
                processed.append(event.event_id)
            except (ExtractionError, ValueError, ValidationError) as exc:
                with self.state.transaction():
                    self.state.db.execute("INSERT OR IGNORE INTO extraction_inbox(consumer,event_id,event_hash,payload,status,error_code,received_at) VALUES(?,?,?,?,'REJECTED',?,?)", (consumer, row["event_id"], digest(row["payload"]), row["payload"], exc.code if isinstance(exc, ExtractionError) else "INPUT_EVENT_INVALID", self.clock()))
        return {"processed_event_ids": processed, "model_called": False}
