"""One-pass extraction + independent support check + atomic immutable publication."""
from __future__ import annotations

import json
import re
import random
import time
from datetime import datetime

from medevolve.ingestion.models import canonical, digest, uid
from medevolve.ingestion.storage import atomic_json
from .budget import BudgetLedger, request_reservation
from .config import ADMISSION_CALLS_PER_UNIT
from .reuse import LineageResponses
from .assertion import check_assertions
from .contracts import validate_completed
from .errors import ExtractionError
from .execution import ExecutionStore
from .gates import UnitRecords, canonicalize, check_semantics, checked_empty_reason, claim_semantics, reduce_records
from .intake import verify_input
from .salvage import keep_unverified, notes_for, resolve_type_conflicts, salvage_draft, settle, unverified_ids
from .models import Coverage, ExtractionCompleted, ExtractionDraft, ExtractionResult, ExtractionUnit, GateReport, ModelMetadata, SupportCheck
from .repository import profile_hash

# Unit failures that fail the run instead of asking a reviewer (provider/account state).
FAILING_CODES = {"MODEL_REQUEST_INVALID", "MODEL_AUTH_FAILED", "MODEL_CREDITS_EXHAUSTED", "MODEL_ACCESS_DENIED", "MODEL_RATE_LIMIT", "MODEL_5XX", "MODEL_PROVIDER_ERROR"}
# After these (and any MODEL_* code) no further unit of the run is attempted.
RUN_STOP_CODES = {"BUDGET_EXHAUSTED", "DEADLINE_EXCEEDED", "MODEL_OUTCOME_UNKNOWN", "INPUT_POLICY_CHANGED", "EXTRACTION_PROFILE_CHANGED", "PROVIDER_USAGE_EXCEEDS_RESERVATION"}
# Raised by a split parent whose children are not all resolved (adaptive runtimes): not a failure of the parent.
SPLIT_CHILDREN_IN_REVIEW = "SPLIT_CHILDREN_IN_REVIEW"
# `on_unresolved: DROP_FAILED` settles a unit by rule for quality failures only; these are provider/account
# state, budget, or broken inputs/state, and keep their usual handling (failure, stop, review).
NOT_SALVAGEABLE = FAILING_CODES | RUN_STOP_CODES | {"WORKER_LEASE_STALE", SPLIT_CHILDREN_IN_REVIEW, "INPUT_MAPPING_INVALID", "CROSS_VERSION_REFERENCE", "UNIT_INVENTORY_CHANGED", "CHILD_COVERAGE_INCOMPLETE", "INPUT_SNAPSHOT_CHANGED", "ACTION_PENDING"}


def request_payload(request) -> dict:
    """The JSON payload of a stored request: its last user message. A backend may append its output contract
    as a trailing system message (openai_compatible), so `messages[-1]` is not the payload. Raises
    KeyError/TypeError/ValueError on a request without one."""
    content = next((m["content"] for m in reversed(request["messages"]) if m.get("role") == "user"), None)
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise TypeError("request payload is not an object")
    return payload


def salvageable(code):
    return code not in NOT_SALVAGEABLE and (not code.startswith("MODEL_") or code == "MODEL_REFUSAL")


class BaselineRuntime:
    supported_variants = ("EXT-B1-DIRECT",)
    def __init__(self, repository, profile, backend, *, sleep=time.sleep, fault=None):
        self.repository, self.profile, self.backend = repository, profile, backend
        self.state, self.artifacts = repository.state, repository.artifacts
        self.execution = ExecutionStore(repository, lease_seconds=max(180, profile.config.backend.request_timeout_seconds + 60))
        self.budget = BudgetLedger(self.execution, profile)
        self.sleep = sleep
        self.fault = fault or (lambda point: None)
        self.preflight_uri = None
        self.lineage_responses = None

    def _receipt_path(self, attempt_id):
        if not re.fullmatch(r"ext_call_[0-9a-f]{32}", attempt_id):
            raise ExtractionError("ATTEMPT_ID_INVALID")
        return self.artifacts.root / "extraction-response-receipts" / (attempt_id + ".json")

    def _persist_response(self, attempt, response):
        data = canonical(response)
        uri = "artifact://sha256/" + digest(data)
        # The link precedes the object: a completed object write can always be
        # recovered after a crash before the SQL response/usage update.
        receipt = {"attempt_id": attempt["attempt_id"], "request_hash": attempt["request_hash"], "response_uri": uri}
        path = self._receipt_path(attempt["attempt_id"])
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != receipt:
                raise ExtractionError("RESPONSE_CONFLICT")
        else:
            atomic_json(path, receipt)
        self.artifacts.put(data)
        self.fault("response_persisted")
        return uri

    def _recover_response(self, attempt):
        path = self._receipt_path(attempt["attempt_id"])
        if not path.exists():
            return None
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if receipt["attempt_id"] != attempt["attempt_id"] or receipt["request_hash"] != attempt["request_hash"]:
                raise ExtractionError("RESPONSE_RECEIPT_INVALID")
            response = self.artifacts.load(receipt["response_uri"])
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise ExtractionError("RESPONSE_RECEIPT_INVALID") from exc
        self.budget.settle(attempt["attempt_id"], receipt["response_uri"], response)
        return response

    def _call(self, lease, unit, kind, body, output_model):
        token_bound, _ = request_reservation(body, self.profile.config.backend)
        if token_bound > self.backend.endpoint["context_length"]:
            raise ExtractionError("CONTEXT_LIMIT_EXCEEDED")
        key = digest([lease.run_id, unit.unit_id, kind, digest(body)])
        while True:
            self.execution.renew(lease)
            calls = self.state.rows("SELECT * FROM extraction_attempts WHERE run_id=? AND logical_key=? ORDER BY attempt_no", (lease.run_id, key))
            last = calls[-1] if calls else None
            if last and not last["response_uri"]:
                self._recover_response(last)
                last = self.state.one("SELECT * FROM extraction_attempts WHERE attempt_id=?", (last["attempt_id"],))
            if last and last["response_uri"]:
                response = self.artifacts.load(last["response_uri"])
                if last["error_code"] == "PROVIDER_USAGE_EXCEEDS_RESERVATION":
                    raise ExtractionError(last["error_code"])
                try:
                    result = self.backend.decode(response, output_model)
                except ExtractionError as exc:
                    with self.state.transaction():
                        self.execution.assert_current(lease)
                        self.state.db.execute("UPDATE extraction_attempts SET status='INVALID',error_code=? WHERE attempt_id=?", (exc.code, last["attempt_id"]))
                    if exc.code not in {"MODEL_RATE_LIMIT", "MODEL_5XX"} or len(calls) >= self.profile.config.backend.max_transport_attempts:
                        raise
                    delay = response.get("retry_after_seconds", min(2 ** len(calls) + random.random(), 60))
                    run = self.repository.run(lease.run_id)
                    remaining = (datetime.fromisoformat(run["deadline"]) - datetime.fromisoformat(self.repository.clock())).total_seconds()
                    if delay >= remaining:
                        raise ExtractionError("DEADLINE_EXCEEDED")
                    self.sleep(delay)
                    last = None
                else:
                    with self.state.transaction():
                        self.execution.assert_current(lease)
                        self.state.db.execute("UPDATE extraction_attempts SET status='VALIDATED',error_code=NULL WHERE attempt_id=?", (last["attempt_id"],))
                    return result, last["attempt_id"]
            elif last and last["status"] != "PREPARED":
                raise ExtractionError("MODEL_OUTCOME_UNKNOWN")
            if last is None and kind != "CONTROL":
                reused = self._reusable(lease.run_id, kind, body)
                if reused is not None:
                    last = self._record_reuse(lease, unit, kind, key, body, *reused)
                    continue
            if last is None:
                last = self.budget.reserve(lease, unit.unit_id, kind, key, body)
            self.budget.start(lease, last["attempt_id"])
            try:
                response = self.backend.send(body)
            except ExtractionError as exc:
                with self.state.transaction():
                    self.execution.assert_current(lease)
                    self.state.db.execute("UPDATE extraction_attempts SET status='OUTCOME_UNKNOWN',accounting_status='UNKNOWN_USAGE',error_code=? WHERE attempt_id=?", (exc.code, last["attempt_id"]))
                    self.budget._update_snapshot(lease.run_id)
                raise
            uri = self._persist_response(last, response)
            self.budget.settle(last["attempt_id"], uri, response)

    def _reusable(self, run_id, kind, body):
        """A validated response to the same request in the reprocess lineage (see reuse.py), or None."""
        if self.lineage_responses is None or self.lineage_responses[0] != run_id:
            enabled = json.loads(self.repository.run(run_id)["checkpoint"]).get("reuse_lineage")
            self.lineage_responses = (run_id, self._reuse_index(run_id, enabled))
        index = self.lineage_responses[1]
        return index.lookup(kind, body, self.profile.config.backend) if index else None

    def _reuse_index(self, run_id, reuse):
        if not reuse:
            return None
        return LineageResponses(self.state, self.artifacts, run_id, self.profile.config.backend,
                                any_model=reuse == "any_model", scope="store" if reuse == "store" else "lineage")

    def _record_reuse(self, lease, unit, kind, key, body, response, source_attempt):
        request_uri = self.artifacts.json(body)
        with self.state.transaction():
            self.execution.assert_current(lease)
            number = self.state.one("SELECT COALESCE(MAX(attempt_no),0)+1 AS n FROM extraction_attempts WHERE unit_id=?", (unit.unit_id,))["n"]
            attempt_id = uid("ext_call")
            self.state.db.execute("INSERT INTO extraction_attempts(attempt_id,run_id,unit_id,attempt_no,request_hash,request_uri,status,reserved_tokens,reserved_cost,created_at,kind,logical_key,pilot_id,fencing_token,accounting_status) VALUES(?,?,?,?,?,?,'PREPARED',0,0,?,?,?,?,?,'REUSED')", (attempt_id, lease.run_id, unit.unit_id, number, digest(body), request_uri, self.repository.clock(), kind, key, self.profile.config.limits.pilot_id, lease.token))
            attempt = self.state.one("SELECT * FROM extraction_attempts WHERE attempt_id=?", (attempt_id,))
        uri = self._persist_response(attempt, response)
        with self.state.transaction():
            self.state.db.execute("UPDATE extraction_attempts SET status='RECEIVED',response_uri=?,usage=? WHERE attempt_id=?", (uri, canonical({"reused_from_attempt_id": source_attempt}).decode(), attempt_id))
            self.budget._update_snapshot(lease.run_id)
        return attempt

    def _unit_problem(self, lease, unit_id, exc):
        """Record a unit's failure as its review task (or FAILED); True when no further unit may be tried.
        With `on_unresolved: DROP_FAILED` a quality failure is settled by rule instead (`_salvage`)."""
        try:
            if self._salvage(lease, unit_id, exc):
                return False
        except ExtractionError as stop:  # the salvage's support check hit a provider/budget stop
            if stop.code == "WORKER_LEASE_STALE":
                raise
            exc = stop
        self.execution.problem(lease, exc.code, unit_id=unit_id, failed=exc.code in FAILING_CODES)
        return exc.code in RUN_STOP_CODES or exc.code.startswith("MODEL_")

    def _salvage(self, lease, unit_id, exc):
        """DROP_FAILED (salvage.py, decision-log 2026-11-28): stage the unit with the records of its last draft
        that pass every gate and have a SUPPORTED verdict (at most one extra support check, for records no
        check of that draft judged), flagged; EMPTY_VALID when none is left. False = not settled here."""
        verified = getattr(self, "verified", None)
        if self.profile.config.on_unresolved != "DROP_FAILED" or not salvageable(exc.code) or verified is None:
            return False
        row = self.state.one("SELECT payload,checkpoint,is_split_parent,disposition FROM extraction_units WHERE run_id=? AND unit_id=?", (lease.run_id, unit_id))
        if not row or row["is_split_parent"] or row["disposition"] != "PENDING":
            return False
        if self.state.one("SELECT 1 FROM extraction_actions a JOIN extraction_attempts c ON c.attempt_id=a.decision_id WHERE a.run_id=? AND a.status='PREPARED' AND c.unit_id=?", (lease.run_id, unit_id)):
            return False
        checkpoint = json.loads(row["checkpoint"])
        state = checkpoint.get("adaptive", {})
        unit = ExtractionUnit.model_validate(self.artifacts.load(state["effective_uri"])) if state.get("effective_uri") else ExtractionUnit.model_validate_json(row["payload"])
        draft_uri, draft_id = (state.get("draft_uri"), state.get("draft_id")) if state.get("draft_uri") else (checkpoint.get("review_draft_uri"), checkpoint.get("review_draft_id"))
        draft = ExtractionDraft.model_validate(self.artifacts.load(draft_uri)) if draft_uri else None
        checks = self._draft_checks(lease.run_id, unit_id, draft_id) if draft is not None else []
        result, excluded, missing = settle(draft, verified, unit, lease.run_id, self.profile, [c for _, c in checks])
        new_check = None
        if missing and self.backend is not None:
            # One support check of the gate-passed records no check of this draft judged (all gate-passed
            # records are sent, as context for the checker, as in `_check`).
            records = salvage_draft(draft, verified, unit, lease.run_id, self.profile).records
            view = self._view(verified, unit, state) if hasattr(self, "_view") else self._source_view(verified, unit)
            payload = {**view, "registries": self.profile.snapshot["registries"], "record_ids": records.record_ids(), "records": records.model_dump(), "empty_reason": None, "producer_attempt_id": draft_id}
            messages = [{"role": "system", "content": self.profile.prompts["local_support_check.v4.txt"]}, {"role": "user", "content": canonical(payload).decode()}]
            try:
                check, call = self._call(lease, unit, "CHECK", self.backend.body(messages, SupportCheck.model_json_schema(), "support_check"), SupportCheck)
            except ExtractionError as error:
                if not salvageable(error.code):
                    raise
            else:
                new_check = (call, check)
                checks.append(new_check)
                result, excluded, _ = settle(draft, verified, unit, lease.run_id, self.profile, [c for _, c in checks])
        records = result.records
        kept = set(records.record_ids())
        used = [(call, check) for call, check in checks if kept & {v.record_id for v in check.verdicts}]
        unverified = {"unverified_record_ids": unverified_ids(records, [c for _, c in checks], verified, unit)} if keep_unverified(self.profile) else {}
        coverage_incomplete = exc.code == "SEMANTIC_COVERAGE_UNRESOLVED" or bool(draft and draft.uncertainty_notes) or not result.table_relations_complete or any(not c.coverage_complete or c.uncertainty_notes for _, c in used)
        salvage = {"rule": "DROP_FAILED", "trigger_code": exc.code, **({"trigger_reason_code": exc.details["reason_code"]} if exc.details.get("reason_code") else {}),
                   "draft_attempt_id": draft_id, "excluded_draft_ids": excluded, "dropped_draft_ids": result.dropped_ids, "dropped_count": len(result.dropped_ids),
                   "check_attempt_ids": [call for call, _ in used], "extra_check_attempt_id": new_check[0] if new_check else None,
                   "records_dropped": bool(result.dropped_ids), "coverage_incomplete": coverage_incomplete, "empty": not kept, **unverified}
        rule_attempt = self._rule_attempt(lease, unit_id, salvage) if not draft_id or not used else None
        self._stage_unit(lease, unit, records, draft_id or rule_attempt, used[-1][0] if used else rule_attempt, None, salvage=salvage)
        with self.state.transaction():
            self.state.audit("extraction", "UNIT_SETTLED_BY_RULE", details={"extraction_run_id": lease.run_id, "unit_id": unit_id, **{k: v for k, v in salvage.items() if k not in {"dropped_draft_ids", "excluded_draft_ids"}}})
        return True

    def _draft_checks(self, run_id, unit_id, draft_id):
        """Validated support checks of this unit that judged exactly this draft (`producer_attempt_id`)."""
        found = []
        for row in self.state.rows("SELECT attempt_id,request_uri,response_uri FROM extraction_attempts WHERE run_id=? AND unit_id=? AND kind='CHECK' AND status='VALIDATED' AND response_uri IS NOT NULL ORDER BY attempt_no", (run_id, unit_id)):
            try:
                payload = request_payload(self.artifacts.load(row["request_uri"]))
                if payload.get("producer_attempt_id") != draft_id:
                    continue
                found.append((row["attempt_id"], SupportCheck.model_validate_json(self.artifacts.load(row["response_uri"])["content"])))
            except (KeyError, TypeError, ValueError):
                continue
        return found

    def _rule_attempt(self, lease, unit_id, salvage):
        """A non-model attempt standing for the rule decision where no draft/check attempt can (kind RULE: no
        call, no cost, outside budgets and reuse, like a reviewer's REVIEW attempt)."""
        attempt = uid("ext_call")
        body = {"rule": "DROP_FAILED", "unit_id": unit_id, "trigger_code": salvage["trigger_code"]}
        request_uri = self.artifacts.json(body)
        response_uri = self.artifacts.json({"test_double": True, "rule": "DROP_FAILED", "salvage": salvage})
        with self.state.transaction():
            self.execution.assert_current(lease)
            number = self.state.one("SELECT COALESCE(MAX(attempt_no),0)+1 AS n FROM extraction_attempts WHERE unit_id=?", (unit_id,))["n"]
            self.state.db.execute("INSERT INTO extraction_attempts(attempt_id,run_id,unit_id,attempt_no,request_hash,request_uri,response_uri,status,reserved_tokens,reserved_cost,created_at,kind,accounting_status) VALUES(?,?,?,?,?,?,?,'VALIDATED',0,0,?,'RULE','SETTLED')", (attempt, lease.run_id, unit_id, number, digest(body), request_uri, response_uri, self.repository.clock()))
        return attempt

    def _source_view(self, verified, unit):
        from .context import range_id
        blocks = {b.block_id: b for b in verified.parsed.blocks}
        return {"unit_id": unit.unit_id, "language": unit.language, "section_path": unit.section_path, "segments": [{"range_id": range_id(unit, s), "block_id": s.block_id, "role": s.role, "block_type": blocks[s.block_id].block_type, "source_start": s.document_start, "source_end": s.document_end, "text": verified.parsed.text[s.document_start:s.document_end]} for s in unit.segments]}

    def _process_unit(self, lease, verified, unit):
        checkpoint = json.loads(self.state.one("SELECT checkpoint FROM extraction_units WHERE unit_id=?", (unit.unit_id,))["checkpoint"])
        if checkpoint.get("review_input") or checkpoint.get("adaptive", {}).get("review_fast_finish"):
            from .adaptive import AdaptiveRuntime
            return AdaptiveRuntime(self.repository, self.profile, self.backend, sleep=self.sleep, fault=self.fault)._process_unit(lease, verified, unit)
        if len(unit.text.encode("utf-8")) > self.profile.config.limits.max_source_context_tokens:
            raise ExtractionError("CONTEXT_LIMIT_EXCEEDED")
        if "TABLE" in unit.obligations:
            # Cell/header/footnote routing arrives with M2-3; never publish a
            # table claim through a prose-only baseline.
            raise ExtractionError("TABLE_CONTEXT_INCOMPLETE")
        prompts = self.profile.prompts
        view = self._source_view(verified, unit)
        payload = {"task_mode": "TEXT_DIRECT", **view, "registries": self.profile.snapshot["registries"], "examples": json.loads(prompts["examples.v2.json"])}
        messages = [{"role": "system", "content": prompts["direct.v2.txt"]}, {"role": "user", "content": canonical(payload).decode()}]
        draft, draft_id = self._call(lease, unit, "EXTRACT", self.backend.body(messages, self.profile.draft_schema(), "extraction_draft"), ExtractionDraft)
        review_draft_uri = self.artifacts.json(draft.model_dump())
        with self.state.transaction():
            self.execution.assert_current(lease)
            self.state.db.execute("UPDATE extraction_units SET checkpoint=json_set(checkpoint,'$.review_draft_uri',?,'$.review_draft_id',?) WHERE unit_id=?", (review_draft_uri, draft_id, unit.unit_id))
        notes = []
        records = canonicalize(draft, verified, unit, lease.run_id, self.profile, notes=notes)
        check_assertions(records, verified, self.profile.rules)
        check_payload = {**view, "registries": self.profile.snapshot["registries"], "record_ids": records.record_ids(), "records": records.model_dump(), "empty_reason": checked_empty_reason(draft, records)}
        check_messages = [{"role": "system", "content": prompts["local_support_check.v4.txt"]}, {"role": "user", "content": canonical(check_payload).decode()}]
        check, check_id = self._call(lease, unit, "CHECK", self.backend.body(check_messages, SupportCheck.model_json_schema(), "support_check"), SupportCheck)
        check_semantics(check, records, verified, unit)
        self._stage_unit(lease, unit, records, draft_id, check_id, check, field_path_rewrites=notes)

    def _stage_unit(self, lease, unit, records, draft_id, check_id, check, *, action=None, adaptive=None, observation=None, field_path_rewrites=None, salvage=None):
        records_uri = self.artifacts.json(records.model_dump())
        rewrites = field_path_rewrites if field_path_rewrites is not None else (adaptive or {}).get("field_path_rewrites")
        report_uri = self.artifacts.json({"status": "PASS", "unit_id": unit.unit_id, "unit_uri": self.artifacts.json(unit.model_dump()), "draft_attempt_id": draft_id, "check_attempt_id": check_id, "semantic_verdict": check.model_dump() if check is not None else None, **({"field_path_rewrites": rewrites} if rewrites else {}), **({"check_attempt_ids": parts} if (parts := (adaptive or {}).get("check_parts")) else {}), **({"salvage": salvage} if salvage else {})})
        with self.state.transaction():
            self.execution.assert_current(lease)
            self.state.db.execute("INSERT INTO extraction_unit_outputs(unit_id,run_id,records_uri,gate_report_uri,draft_attempt_id,check_attempt_id) VALUES(?,?,?,?,?,?)", (unit.unit_id, lease.run_id, records_uri, report_uri, draft_id, check_id))
            self.state.db.execute("UPDATE extraction_units SET disposition=?,checkpoint=json_set(checkpoint,'$.records_uri',?,'$.gate_report_uri',?) WHERE run_id=? AND unit_id=?", ("PASSED" if records.record_ids() else "EMPTY_VALID", records_uri, report_uri, lease.run_id, unit.unit_id))
            if action:
                self.state.db.execute("UPDATE extraction_actions SET status='COMPLETED',observation=? WHERE action_id=?", (canonical(observation).decode(), action))
                self.state.db.execute("UPDATE extraction_units SET checkpoint=json_set(checkpoint,'$.adaptive',json(?)) WHERE unit_id=?", (canonical(adaptive).decode(), unit.unit_id))
            self.state.db.execute("UPDATE extraction_runs SET checkpoint=json_set(checkpoint,'$.processed_units',(SELECT COUNT(*) FROM extraction_unit_outputs WHERE run_id=?)) WHERE run_id=?", (lease.run_id, lease.run_id))
        self.fault("unit_staged")

    def _source_state(self, version_id):
        return self.state.one("SELECT d.current_version_id,d.removed_at FROM documents d JOIN document_versions v ON v.document_id=d.document_id WHERE v.document_version_id=?", (version_id,))

    def _validate_inventory(self, verified, rows, run):
        return None

    def _completed_event(self, result, uri, completed_at):
        return ExtractionCompleted(event_id="evt_" + digest([result.extraction_run_id, "extraction.completed"])[:32], extraction_run_id=result.extraction_run_id, document_version_id=result.document_version_id, result_uri=uri, result_hash=digest(result.model_dump()), extraction_profile_hash=result.extraction_profile_hash, mention_count=len(result.mentions), claim_count=len(result.claims), completed_at=completed_at)

    def _commit(self, lease, verified):
        run = self.repository.run(lease.run_id)
        all_rows = self.repository.units(lease.run_id)
        rows = [r for r in all_rows if not r["is_split_parent"]]
        checkpoint = json.loads(run["checkpoint"])
        originals = [r for r in all_rows if r["parent_unit_id"] is None]
        self._validate_inventory(verified, all_rows, run)
        if len(originals) != checkpoint["required_units"] or digest([json.loads(r["payload"]) for r in originals]) != checkpoint["unit_ledger_hash"]:
            raise ExtractionError("UNIT_INVENTORY_CHANGED")
        if any(row["disposition"] not in {"PASSED", "EMPTY_VALID"} for row in all_rows):
            raise ExtractionError("COVERAGE_INCOMPLETE")
        outputs = self.state.rows("SELECT * FROM extraction_unit_outputs WHERE run_id=? ORDER BY unit_id", (lease.run_id,))
        if self.state.one("SELECT COUNT(*) AS n FROM extraction_actions WHERE run_id=? AND status='PREPARED'", (lease.run_id,))["n"]:
            raise ExtractionError("ACTION_PENDING")
        if {r["unit_id"] for r in outputs} != {r["unit_id"] for r in rows}:
            raise ExtractionError("COVERAGE_INCOMPLETE")
        groups = [UnitRecords.model_validate(self.artifacts.load(r["records_uri"])) for r in outputs]
        conflicts = []
        if self.profile.config.on_unresolved == "DROP_FAILED":
            # Two units typed one occurrence differently: the occurrence is dropped, not sent to review.
            groups, conflicts = resolve_type_conflicts(groups)
        records = reduce_records(groups)
        calls = self.state.rows("SELECT attempt_id,kind,request_hash,request_uri,response_uri,status,usage,accounting_status,accounted_tokens,accounted_cost FROM extraction_attempts WHERE run_id=? ORDER BY attempt_no,attempt_id", (lease.run_id,))
        source_state = self._source_state(verified.event.document_version_id)
        actions = self.state.rows("SELECT * FROM extraction_actions WHERE run_id=? ORDER BY created_at,action_id", (lease.run_id,))
        trace_uri = self.artifacts.json({"extraction_run_id": lease.run_id, "preflight_uri": self.preflight_uri, "source_state": source_state, "calls": calls, "actions": actions, "units": all_rows, "unit_outputs": outputs, "profile_snapshot": self.profile.snapshot, "budget": self.budget.snapshot(lease.run_id), **({"type_conflicts_dropped": [list(c) for c in conflicts]} if conflicts else {})})
        coverage = Coverage(required_units=len(rows), passed_units=sum(r["disposition"] == "PASSED" for r in rows), empty_valid_units=sum(r["disposition"] == "EMPTY_VALID" for r in rows), unresolved_units=0)
        backend, prompts = self.profile.config.backend, self.profile.prompts
        result = ExtractionResult(extraction_run_id=lease.run_id, document_version_id=verified.event.document_version_id, source_id=verified.event.source_id, language=verified.event.language, input_manifest_hash=verified.manifest_hash, chunk_manifest_hash=verified.chunk_manifest_hash, extraction_profile_hash=run["profile_hash"], source_currentness="REMOVED" if source_state["removed_at"] else "CURRENT" if source_state["current_version_id"] == verified.event.document_version_id else "SUPERSEDED", **records.model_dump(), coverage=coverage, gate_report=GateReport(status="PASS"), uncertainty_notes=self._review_notes(outputs) + [f"TYPE_CONFLICT_DROPPED:{start}-{end}" for start, end in conflicts], model_metadata=ModelMetadata(provider=backend.provider, model_id=backend.model_id, model_revision=backend.revision, prompt_hash=digest({name: text for name,text in prompts.items() if name.endswith('.txt')}), examples_hash=digest(prompts["examples.v2.json"]), schema_hash=digest(ExtractionResult.model_json_schema()), registry_hash=self.profile.registry_hash, parameters={"temperature": backend.temperature, "max_output_tokens": backend.max_output_tokens}, tool_versions={"runtime": self.profile.snapshot["runtime_version"], "execution_variant":run["variant"], "grounding": "exact-source-map-v1"}, trace_uri=trace_uri))
        uri = self.artifacts.json(result.model_dump())
        event = self._completed_event(result, uri, self.repository.clock())
        validate_completed(event.model_dump(), self.artifacts, verified, self.profile, variant=run["variant"])
        self.fault("result_artifact_written")
        with self.state.transaction():
            current = self.execution.assert_current(lease)
            if current["deadline"] <= self.repository.clock():
                raise ExtractionError("DEADLINE_EXCEEDED")
            if self._source_state(verified.event.document_version_id) != source_state:
                raise ExtractionError("COMMIT_SOURCE_STATE_CHANGED")
            source = self.state.one("SELECT config_hash FROM sources WHERE source_id=?", (verified.event.source_id,))
            if source["config_hash"] != run["source_policy_hash"]:
                raise ExtractionError("INPUT_POLICY_CHANGED")
            existing = self.state.one("SELECT * FROM extraction_results WHERE run_id=?", (lease.run_id,))
            if existing:
                return existing
            if self.state.one("SELECT COUNT(*) AS n FROM extraction_units WHERE run_id=? AND disposition NOT IN ('PASSED','EMPTY_VALID')", (lease.run_id,))["n"]:
                raise ExtractionError("COVERAGE_INCOMPLETE")
            self._insert_records(lease.run_id, result)
            self.state.db.execute("INSERT INTO extraction_results(run_id,result_hash,result_uri,schema_version,coverage,gate_report,committed_at) VALUES(?,?,?,'2.0',?,?,?)", (lease.run_id, event.result_hash, uri, canonical(coverage.model_dump()).decode(), canonical(result.gate_report.model_dump()).decode(), event.completed_at))
            self.state.db.execute("INSERT INTO outbox_events(event_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,?,?,?)", (event.event_id, event.event_type, lease.run_id, canonical(event.model_dump()).decode(), event.completed_at))
            self.state.db.execute("UPDATE extraction_runs SET status='COMPLETED',finished_at=?,checkpoint=json_set(checkpoint,'$.phase','COMPLETED') WHERE run_id=?", (event.completed_at, lease.run_id))
            self.state.audit("extraction", "RESULT_COMMITTED", source_id=verified.event.source_id, details={"extraction_run_id": lease.run_id, "result_hash": event.result_hash})
            self.fault("before_commit_end")
        return self.state.one("SELECT * FROM extraction_results WHERE run_id=?", (lease.run_id,))

    def _review_notes(self, outputs):
        """Rule warnings a reviewer kept in a correction stay visible in the published result."""
        notes = []
        for output in outputs:
            report = self.artifacts.load(output["gate_report_uri"])
            if report.get("salvage"):
                notes.extend(notes_for(output["unit_id"], report["salvage"]))
            review = report.get("human_review")
            for warning in (review or {}).get("warnings", []):
                notes.append(f"REVIEWER_KEPT_DESPITE_RULE:{warning['code']}:{warning['claim_id']}")
        return notes

    def _insert_records(self, run_id, result):
        links = []
        for item in result.evidence_spans:
            self.state.db.execute("INSERT INTO evidence_spans(evidence_id,run_id,document_version_id,start_char,end_char,quote_hash,payload) VALUES(?,?,?,?,?,?,?)", (item.evidence_id, run_id, item.document_version_id, item.start_char, item.end_char, item.quote_hash, canonical(item.model_dump()).decode()))
        for item in result.mentions:
            self.state.db.execute("INSERT INTO mentions(mention_id,run_id,occurrence_key,payload) VALUES(?,?,?,?)", (item.mention_id, run_id, digest([result.document_version_id, item.start_char, item.end_char, item.entity_type]), canonical(item.model_dump()).decode()))
            links.extend((item.mention_id, e, "surface", "ARGUMENT", "SUPPORTS") for e in item.evidence_ids)
        for item in result.mention_links:
            self.state.db.execute("INSERT INTO mention_links(mention_link_id,run_id,from_id,link_type,to_id,payload) VALUES(?,?,?,?,?,?)", (item.mention_link_id, run_id, item.from_mention_id, item.link_type, item.to_mention_id, canonical(item.model_dump()).decode()))
            links.extend((item.mention_link_id, e, "link_type", "CONTEXT", "SUPPORTS") for e in item.evidence_ids)
        for item in result.descriptions:
            self.state.db.execute("INSERT INTO description_candidates(description_candidate_id,run_id,subject_id,description_hash,payload) VALUES(?,?,?,?,?)", (item.description_candidate_id, run_id, item.subject_mention_id, digest([item.text, item.description_type]), canonical(item.model_dump()).decode()))
            links.extend((item.description_candidate_id, e.evidence_id, e.field_path, e.role, e.stance) for e in item.evidence_links)
        for item in result.claims:
            self.state.db.execute("INSERT INTO claim_candidates(claim_candidate_id,run_id,subject_id,object_id,normalized_claim_hash,payload) VALUES(?,?,?,?,?,?)", (item.claim_candidate_id, run_id, item.subject_mention_id, item.object_mention_id, digest(claim_semantics(item)), canonical(item.model_dump()).decode()))
            links.extend((item.claim_candidate_id, e.evidence_id, e.field_path, e.role, e.stance) for e in item.evidence_links)
        for record_id, evidence_id, field, role, stance in sorted(set(links)):
            self.state.db.execute("INSERT INTO record_evidence_links(run_id,record_id,evidence_id,field_path,role,stance) VALUES(?,?,?,?,?,?)", (run_id, record_id, evidence_id, field, role, stance))

    def report(self, run_id):
        run = self.repository.run(run_id)
        result = self.state.one("SELECT result_hash,result_uri FROM extraction_results WHERE run_id=?", (run_id,))
        attempts = self.state.rows("SELECT response_uri FROM extraction_attempts WHERE run_id=? AND response_uri IS NOT NULL", (run_id,))
        observed = any(self.artifacts.load(row["response_uri"]).get("test_double") is False for row in attempts)
        control = self.state.rows("SELECT response_uri FROM extraction_attempts WHERE run_id=? AND kind='CONTROL' AND response_uri IS NOT NULL", (run_id,))
        adaptive_observed = any(self.artifacts.load(r["response_uri"]).get("test_double") is False and self.artifacts.load(r["response_uri"]).get("tool_calls") for r in control)
        return {"run_id": run_id, "status": run["status"], "checkpoint": json.loads(run["checkpoint"]), "budget": self.budget.snapshot(run_id), "pilot_budget": self.state.one("SELECT * FROM extraction_pilot_budgets WHERE pilot_id=?", (self.profile.config.limits.pilot_id,)), "real_model_observed": observed, "agentic_success": bool(run["variant"]=='EXT-FULL' and run["status"]=='COMPLETED' and adaptive_observed), "result": result, "units": self.state.rows("SELECT unit_id,disposition FROM extraction_units WHERE run_id=? ORDER BY unit_id", (run_id,))}

    def run(self, run_id):
        run = self.repository.run(run_id)
        if self.state.one("SELECT run_id FROM extraction_results WHERE run_id=?", (run_id,)):
            return self.report(run_id)
        if self.profile.snapshot_override is not None:
            raise ExtractionError("HISTORICAL_PROFILE_READ_ONLY")
        if run["variant"] not in self.supported_variants:
            raise ExtractionError("VARIANT_NOT_IMPLEMENTED")
        if run["profile_hash"] != profile_hash(self.profile, run["variant"]):
            raise ExtractionError("EXTRACTION_PROFILE_CHANGED")
        if self.backend is None:
            # Commit-only (e.g. after a reviewer corrected the last open unit): no model may be called. A
            # pending split parent needs none: it only settles once its children are resolved.
            if any(r["disposition"] == "PENDING" and not r["is_split_parent"] for r in self.repository.units(run_id)):
                raise ExtractionError("MODEL_BACKEND_REQUIRED")
        else:
            self.preflight_uri = self.artifacts.json(self.backend.preflight())
        lease = self.execution.acquire(run_id)
        try:
            verified = verify_input(self.state, self.artifacts, json.loads(run["input_snapshot"])["event"], self.profile)
            if (verified.manifest_hash, verified.chunk_manifest_hash, verified.source_policy_hash) != (run["input_manifest_hash"], run["chunk_manifest_hash"], run["source_policy_hash"]):
                raise ExtractionError("INPUT_SNAPSHOT_CHANGED")
            self.verified = verified
            rows = self.repository.units(run_id)
            self._validate_inventory(verified, rows, run)
            checkpoint = json.loads(run["checkpoint"])
            originals = [r for r in rows if r["parent_unit_id"] is None]
            if len(originals) != checkpoint["required_units"] or digest([json.loads(r["payload"]) for r in originals]) != checkpoint["unit_ledger_hash"]:
                raise ExtractionError("UNIT_INVENTORY_CHANGED")
            for row in rows:
                unit = ExtractionUnit.model_validate_json(row["payload"])
                if unit.unit_id != row["unit_id"] or unit.unit_key != row["unit_key"] or unit.document_version_id != verified.event.document_version_id or unit.primary_chunk_id not in {c.chunk_id for c in verified.chunks}:
                    raise ExtractionError("INPUT_MAPPING_INVALID")
                for segment in unit.segments:
                    if unit.text[segment.unit_start:segment.unit_end] != verified.parsed.text[segment.document_start:segment.document_end]:
                        raise ExtractionError("INPUT_MAPPING_INVALID")
            # `reprocess --reuse-responses`: validated responses of the lineage are replayed without a call
            # (reuse.py); "store" (cycle pipeline): those of any run in the store. Otherwise a run is an
            # independent replicate and calls the model again.
            self.lineage_responses = (run_id, self._reuse_index(run_id, checkpoint.get("reuse_lineage")))
            # Admission counts the units still to do (resolved units, e.g. corrected by a reviewer, need no call),
            # at the variant's expected calls per unit (EXT-FULL spends more than EXTRACT + CHECK on hard units).
            limits = self.profile.config.limits
            per_unit = limits.admission_calls_per_unit or ADMISSION_CALLS_PER_UNIT[run["variant"]]
            if sum(r["disposition"] == "PENDING" and not r["is_split_parent"] for r in rows) * per_unit - (len(self.lineage_responses[1].index) if self.lineage_responses[1] else 0) > limits.max_model_calls_per_run:
                raise ExtractionError("BUDGET_ADMISSION_DENIED")
            for row in rows:
                if row["disposition"] in {"PASSED", "EMPTY_VALID"}:
                    continue
                if row["disposition"] != "PENDING":
                    continue
                if row["parent_unit_id"] is not None:
                    continue  # The parent drives its durable child inventory.
                unit = ExtractionUnit.model_validate_json(row["payload"])
                try:
                    self._process_unit(lease, verified, unit)
                except ExtractionError as exc:
                    if exc.code == "WORKER_LEASE_STALE":
                        raise
                    if exc.code == SPLIT_CHILDREN_IN_REVIEW:
                        # The children carry the review tasks; the parent stays PENDING and settles, without a
                        # model call, once they are resolved.
                        if exc.details.get("stop_run"):
                            break
                        continue
                    if self._unit_problem(lease, unit.unit_id, exc):
                        break
            current_rows = self.repository.units(run_id)
            if all(r["disposition"] in {"PASSED", "EMPTY_VALID"} for r in current_rows):
                self._commit(lease, verified)
            elif self.state.one("SELECT 1 FROM extraction_review_tasks WHERE run_id=? AND status='OPEN'", (run_id,)):
                # Units still wait for a reviewer although this pass raised no new problem (e.g. a split parent
                # waiting for its children): the run waits for review, it is not left RUNNING.
                self.execution.await_review(lease)
            return self.report(run_id)
        except ExtractionError as exc:
            if exc.code == "WORKER_LEASE_STALE":
                raise
            self.execution.problem(lease, exc.code)
            return self.report(run_id)
        finally:
            self.execution.release(lease)
