"""Fixed feedback pipeline and an observation-driven native-tool controller."""
import json
import re

from medevolve.ingestion.models import canonical, digest
from .assertion import check_assertions
from .context import assemble, check_table_rows, context_options, expand_context, prepare_table
from .errors import ExtractionError
from .gates import UnitRecords, canonicalize, check_semantics
from .models import ControllerDraft, ExtractionDecision, ExtractionDraft, ExtractionUnit, SupportCheck
from .runtime import BaselineRuntime


class AdaptiveRuntime(BaselineRuntime):
    supported_variants = ("EXT-B2-FIXED", "EXT-FULL")

    def _load_state(self, unit):
        row = self.state.one("SELECT checkpoint FROM extraction_units WHERE unit_id=?", (unit.unit_id,))
        return json.loads(row["checkpoint"]).get("adaptive", {"decisions": 0, "repairs": 0, "context_reads": 0, "no_progress": 0})

    def _save(self, lease, unit, state):
        with self.state.transaction():
            self.execution.assert_current(lease)
            self.state.db.execute("UPDATE extraction_units SET checkpoint=json_set(checkpoint,'$.adaptive',json(?)) WHERE run_id=? AND unit_id=?", (canonical(state).decode(), lease.run_id, unit.unit_id))

    def _effective(self, unit, state):
        if not state.get("effective_uri"):
            return unit
        value = ExtractionUnit.model_validate(self.artifacts.load(state["effective_uri"]))
        if value.unit_id != unit.unit_id or value.document_version_id != unit.document_version_id:
            raise ExtractionError("CROSS_VERSION_REFERENCE")
        return value

    def _error(self, state, code, details=None):
        state["ready"] = False
        state["error_code"] = code
        report = {"code": code, "draft_id": state.get("draft_id"), "record_ids": self._record_ids(state),"details":details or {},"semantic_feedback_uri":state.get("semantic_feedback_uri")}
        state["error_report_uri"] = self.artifacts.json(report)
        state["error_report_id"] = "gate_" + digest(report)[:32]

    def _record_ids(self, state):
        if not state.get("draft_uri"):
            return []
        draft = ExtractionDraft.model_validate(self.artifacts.load(state["draft_uri"]))
        return [*[m.mention_id for m in draft.mentions], *[l.link_id for l in draft.mention_links], *[d.description_id for d in draft.descriptions], *[c.claim_id for c in draft.claims]]

    def _view(self, verified, unit, state):
        view = self._source_view(verified, unit)
        if state.get("table"):
            view["table"] = state["table"]
        return view

    def _extract(self, lease, verified, unit, state, mode="TEXT_DIRECT"):
        if len(unit.text.encode("utf-8")) > self.profile.config.limits.max_source_context_tokens:
            raise ExtractionError("CONTEXT_LIMIT_EXCEEDED")
        prompts = self.profile.prompts
        payload = {**self._view(verified, unit, state), "task_mode": mode, "registries": self.profile.snapshot["registries"], "examples": json.loads(prompts["examples.v1.json"])}
        prompt = prompts["direct.v1.txt"]
        if mode == "TEXT_STAGED":
            messages = [{"role": "system", "content": prompts["mentions.v1.txt"]}, {"role": "user", "content": canonical(payload).decode()}]
            seed, seed_id = self._call(lease, unit, "MENTIONS", self.backend.body(messages, ExtractionDraft.model_json_schema(), "extraction_draft"), ExtractionDraft)
            state.update(draft_id=seed_id, draft_uri=self.artifacts.json(seed.model_dump()))
            self._save(lease, unit, state)
            if seed.claims or seed.descriptions:
                raise ExtractionError("STAGED_MENTION_CONTRACT_INVALID")
            canonicalize(seed, verified, unit, lease.run_id, self.profile)
            payload["grounded_mention_draft"] = seed.model_dump()
            prompt = prompts["direct.v1.txt"] + "\n" + prompts["staged.v1.txt"]
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": canonical(payload).decode()}]
        draft, call = self._call(lease, unit, "EXTRACT", self.backend.body(messages, ExtractionDraft.model_json_schema(), "extraction_draft"), ExtractionDraft)
        state.update(draft_id=call, draft_uri=self.artifacts.json(draft.model_dump()), records_uri=None, ready=False, error_code=None)
        self._save(lease, unit, state)
        if mode == "TEXT_STAGED" and draft.mentions != seed.mentions:
            raise ExtractionError("STAGED_MENTIONS_CHANGED")

    def _resolve(self, lease, verified, unit, state):
        if not state.get("draft_uri"):
            raise ExtractionError("DRAFT_REQUIRED")
        draft = ExtractionDraft.model_validate(self.artifacts.load(state["draft_uri"]))
        records = canonicalize(draft, verified, unit, lease.run_id, self.profile)
        check_assertions(records, verified, self.profile.rules)
        check_table_rows(verified, unit, records)
        state.update(records_uri=self.artifacts.json(records.model_dump()), error_code=None, ready=False)
        return records

    def _check(self, lease, verified, unit, state):
        records = self._resolve(lease, verified, unit, state)
        draft = ExtractionDraft.model_validate(self.artifacts.load(state["draft_uri"]))
        payload = {**self._view(verified, unit, state), "registries": self.profile.snapshot["registries"], "record_ids": records.record_ids(), "records": records.model_dump(), "empty_reason": draft.empty_reason, "producer_attempt_id": state["draft_id"]}
        messages = [{"role": "system", "content": self.profile.prompts["local_support_check.v1.txt"]}, {"role": "user", "content": canonical(payload).decode()}]
        result, call = self._call(lease, unit, "CHECK", self.backend.body(messages, SupportCheck.model_json_schema(), "support_check"), SupportCheck)
        state["semantic_feedback_uri"] = self.artifacts.json({"producer_attempt_id":state["draft_id"],"check":result.model_dump(),"records":records.model_dump()})
        check_semantics(result, records, verified, unit)
        state.update(check_id=call, check_uri=self.artifacts.json(result.model_dump()), ready=True, error_code=None, ready_report_id="gate_" + digest([call, state["records_uri"]])[:32])
        return records, result

    def _repair(self, lease, verified, unit, state, target_ids):
        previous = state.get("draft_id")
        old_draft = ExtractionDraft.model_validate(self.artifacts.load(state["draft_uri"])) if state.get("draft_uri") else None
        invalid = None
        if not state.get("draft_uri"):
            last = self.state.one("SELECT response_uri,attempt_id FROM extraction_attempts WHERE unit_id=? AND kind IN ('EXTRACT','MENTIONS','REPAIR') ORDER BY attempt_no DESC LIMIT 1", (unit.unit_id,))
            if last and last["response_uri"]:
                invalid = self.artifacts.load(last["response_uri"]).get("content")
                previous = last["attempt_id"]
        payload = {**self._view(verified, unit, state), "registries": self.profile.snapshot["registries"], "previous_draft": self.artifacts.load(state["draft_uri"]) if state.get("draft_uri") else None, "invalid_response": invalid, "error_code": state.get("error_code"), "error_report_id": state.get("error_report_id"), "parent_attempt_id": previous, "target_record_ids": target_ids}
        payload["gate_report"] = self.artifacts.load(state["error_report_uri"]) if state.get("error_report_uri") else None
        feedback = self.artifacts.load(state["semantic_feedback_uri"]) if state.get("semantic_feedback_uri") else None
        payload["semantic_feedback"] = feedback if feedback and feedback["producer_attempt_id"] == previous else None
        messages = [{"role": "system", "content": self.profile.prompts["direct.v1.txt"] + "\n" + self.profile.prompts["targeted_repair.v1.txt"]}, {"role": "user", "content": canonical(payload).decode()}]
        draft, call = self._call(lease, unit, "REPAIR", self.backend.body(messages, ExtractionDraft.model_json_schema(), "extraction_draft"), ExtractionDraft)
        with self.state.transaction():
            self.execution.assert_current(lease)
            self.state.db.execute("UPDATE extraction_attempts SET parent_attempt_id=? WHERE attempt_id=?", (previous, call))
        if old_draft:
            for field, identity in (("mentions", "mention_id"), ("mention_links", "link_id"), ("descriptions", "description_id"), ("claims", "claim_id")):
                unchanged = {getattr(item,identity):item for item in getattr(old_draft,field) if getattr(item,identity) not in target_ids}
                after = {getattr(item,identity):item for item in getattr(draft,field)}
                if any(after.get(key) != value for key,value in unchanged.items()):
                    raise ExtractionError("TARGETED_REPAIR_SCOPE_CHANGED")
        state.update(draft_id=call, draft_uri=self.artifacts.json(draft.model_dump()), records_uri=None, ready=False, error_code=None)

    def _finish(self, lease, unit, state, *, action=None, observation=None):
        if not state.get("ready"):
            raise ExtractionError("FINISH_PRECONDITION_UNMET")
        records = UnitRecords.model_validate(self.artifacts.load(state["records_uri"]))
        check = SupportCheck.model_validate(self.artifacts.load(state["check_uri"]))
        state.pop("pending_action", None)
        self._stage_unit(lease, unit, records, state["draft_id"], state["check_id"], check, action=action, adaptive=state, observation=observation)

    def _context_options(self, verified, unit):
        return context_options(verified, unit)

    def _fixed(self, lease, verified, original, state):
        limits = self.profile.config.limits
        while not state.get("ready"):
            unit = self._effective(original, state)
            pending = state.get("fixed_pending", False)
            if not pending and state.get("error_code") == "CONTEXT_UNRESOLVED" and state["context_reads"] < limits.max_context_reads_per_unit:
                options = self._context_options(verified, unit)
                selected = next(((kind, ids) for kind, ids in options.items() if ids), None)
                if selected:
                    state["context_reads"] += 1
                    state["effective_uri"] = self.artifacts.json(expand_context(verified, unit, *selected).model_dump())
            if not pending and state["repairs"] >= limits.max_repairs_per_unit:
                raise ExtractionError(state.get("error_code") or "REPAIR_LIMIT_EXCEEDED")
            if not pending:
                state["repairs"] += 1
            # Record the repair intent before its paid call; the body hash and
            # response journal make a crash retry reuse that same repair.
            state["fixed_pending"] = True
            self._save(lease, original, state)
            try:
                self._repair(lease, verified, self._effective(original, state), state, self._record_ids(state))
                self._check(lease, verified, self._effective(original, state), state)
            except ExtractionError as exc:
                self._error(state, exc.code, exc.details)
                if exc.code.startswith("MODEL_") or exc.code in {"BUDGET_EXHAUSTED", "DEADLINE_EXCEEDED"}:
                    self._save(lease, original, state)
                    raise
            state["fixed_pending"] = False
            self._save(lease, original, state)
        self._finish(lease, self._effective(original, state), state)

    def _observation(self, lease, verified, unit, state):
        return {"unit": self._view(verified, unit, state), "profile_id": self.profile.config.profile_id, "draft_id": state.get("draft_id"), "error_code": state.get("error_code"), "error_report_id": state.get("error_report_id"), "ready": state.get("ready", False), "ready_report_id": state.get("ready_report_id"), "record_ids": self._record_ids(state) or [unit.unit_id], "context_options": self._context_options(verified, unit), "repairs_remaining": self.profile.config.limits.max_repairs_per_unit - state["repairs"], "context_reads_remaining": self.profile.config.limits.max_context_reads_per_unit - state["context_reads"], "budget": self.budget.snapshot(lease.run_id)}

    def _choose(self, lease, verified, original, state):
        unit = self._effective(original, state)
        if state.get("pending_action"):
            return ExtractionDecision.model_validate(state["pending_action"])
        if not state.get("pending_control_uri"):
            if state["decisions"] >= self.profile.config.limits.max_adaptive_decisions_per_unit:
                raise ExtractionError("DECISION_LIMIT_EXCEEDED")
            if "tools" not in self.backend.endpoint.get("supported_parameters", []) or self.backend.endpoint.get("supports_tool_choice", {}).get("auto") is False:
                raise ExtractionError("MODEL_TOOL_CALLING_UNSUPPORTED")
            observation = self._observation(lease, verified, unit, state)
            if state.get("error_report_uri"):
                observation["gate_report"] = self.artifacts.load(state["error_report_uri"])
            observation_id = "obs_" + digest(observation)[:32]
            observation["observation_id"] = observation_id
            messages = [{"role": "system", "content": self.profile.prompts["controller.v1.txt"]}]
            previous = self.state.rows("SELECT decision,observation FROM extraction_actions WHERE run_id=? AND status='COMPLETED' ORDER BY created_at,action_id", (lease.run_id,))
            for row in previous:
                decision = json.loads(row["decision"])
                if decision.get("arguments", {}).get("unit_id", unit.unit_id) == unit.unit_id:
                    messages.append({"role": "user", "content": canonical({"previous_action": decision["action"], "tool_observation": json.loads(row["observation"])}).decode()})
            messages.append({"role": "user", "content": canonical(observation).decode()})
            state["pending_control_uri"] = self.artifacts.json(self.backend.tool_body(messages, ControllerDraft.model_json_schema()))
            state["observation_id"] = observation_id
            state["decisions"] += 1
            self._save(lease, original, state)
        draft, call = self._call(lease, unit, "CONTROL", self.artifacts.load(state["pending_control_uri"]), ControllerDraft)
        decision = ExtractionDecision(extraction_run_id=lease.run_id, decision_id=call, plan_revision=1, observation_ids=[state["observation_id"]], **draft.model_dump())
        action_id = "action_" + digest([lease.run_id, call])[:32]
        args = decision.arguments
        if hasattr(args, "unit_id") and args.unit_id != original.unit_id:
            raise ExtractionError("ACTION_SCOPE_DENIED")
        if hasattr(args, "profile_id") and args.profile_id != self.profile.config.profile_id:
            raise ExtractionError("ACTION_SCOPE_DENIED")
        if decision.action == "GET_CONTEXT":
            if state["context_reads"] >= self.profile.config.limits.max_context_reads_per_unit:
                raise ExtractionError("CONTEXT_READ_LIMIT_EXCEEDED")
            state["context_reads"] += 1
        if decision.action == "REPAIR_RECORDS":
            if args.draft_id != state.get("draft_id") or args.error_report_id != state.get("error_report_id") or not set(args.target_record_ids).issubset(self._record_ids(state) or [unit.unit_id]):
                raise ExtractionError("ACTION_SCOPE_DENIED")
            if state["repairs"] >= self.profile.config.limits.max_repairs_per_unit:
                raise ExtractionError("REPAIR_LIMIT_EXCEEDED")
            state["repairs"] += 1
        state.pop("pending_control_uri", None)
        state["pending_action"] = decision.model_dump()
        with self.state.transaction():
            self.execution.assert_current(lease)
            self.state.db.execute("INSERT INTO extraction_actions(action_id,run_id,decision_id,decision,status,fencing_token,created_at) VALUES(?,?,?,?,'PREPARED',?,?)", (action_id, lease.run_id, call, canonical(decision.model_dump()).decode(), lease.token, self.repository.clock()))
            self.state.db.execute("UPDATE extraction_attempts SET action_id=? WHERE attempt_id=?", (action_id, call))
            self.state.db.execute("UPDATE extraction_units SET checkpoint=json_set(checkpoint,'$.adaptive',json(?)) WHERE unit_id=?", (canonical(state).decode(), unit.unit_id))
        return decision

    def _execute(self, lease, verified, original, state, decision):
        unit = self._effective(original, state)
        args, action = decision.arguments, decision.action
        before = digest({key: state.get(key) for key in ("draft_uri", "effective_uri", "error_code", "ready", "records_uri")})
        action_id = "action_" + digest([lease.run_id, decision.decision_id])[:32]
        code = "OK"
        try:
            if action == "INSPECT_UNIT":
                pass  # Its source view is part of the persisted observation.
            elif action == "GET_CONTEXT":
                expanded = expand_context(verified, unit, args.context_kind, args.block_ids)
                if len(expanded.text.encode("utf-8")) > self.profile.config.limits.max_source_context_tokens:
                    raise ExtractionError("CONTEXT_LIMIT_EXCEEDED")
                state.update(effective_uri=self.artifacts.json(expanded.model_dump()), records_uri=None, ready=False)
            elif action == "EXTRACT_RECORDS":
                self._extract(lease, verified, unit, state, args.mode)
            elif action in {"RESOLVE_SPANS", "CHECK_RECORDS"}:
                if args.draft_id != state.get("draft_id"):
                    raise ExtractionError("ACTION_SCOPE_DENIED")
                self._resolve(lease, verified, unit, state) if action == "RESOLVE_SPANS" else self._check(lease, verified, unit, state)
            elif action == "REPAIR_RECORDS":
                self._repair(lease, verified, unit, state, args.target_record_ids)
            elif action == "SPLIT_UNIT":
                self._split(lease, verified, original, state)
            elif action == "REQUEST_REVIEW":
                allowed = {*self._record_ids(state), original.unit_id}
                if state.get("records_uri"):
                    allowed.update(UnitRecords.model_validate(self.artifacts.load(state["records_uri"])).record_ids())
                if not set(args.unresolved_ids).issubset(allowed) or not set(args.artifact_refs).issubset({v for k, v in state.items() if k.endswith("_uri") and isinstance(v, str)}):
                    raise ExtractionError("ACTION_SCOPE_DENIED")
                self.execution.problem(lease, args.reason_code, unit_id=original.unit_id)
                state["review_requested"] = True
            elif action == "FINISH_UNIT":
                if args.report_id != state.get("ready_report_id") or args.disposition not in {"PASSED", "EMPTY_VALID"}:
                    raise ExtractionError("FINISH_PRECONDITION_UNMET")
                records = UnitRecords.model_validate(self.artifacts.load(state["records_uri"])) if state.get("records_uri") else None
                if not state.get("ready") or args.disposition != ("PASSED" if records and records.record_ids() else "EMPTY_VALID"):
                    raise ExtractionError("FINISH_PRECONDITION_UNMET")
                observation = {"action_id": action_id, "result_code": "UNIT_FINISHED", "unit_id": original.unit_id, "budget": self.budget.snapshot(lease.run_id)}
                self._finish(lease, unit, state, action=action_id, observation=observation)
                return True
            else:
                raise ExtractionError("FINISH_UNIT_REQUIRED")
        except ExtractionError as exc:
            self._error(state, exc.code, exc.details)
            code = exc.code
        after = digest({key: state.get(key) for key in ("draft_uri", "effective_uri", "error_code", "ready", "records_uri")})
        state["no_progress"] = state["no_progress"] + 1 if before == after else 0
        state.pop("pending_action", None)
        observation = {"action_id": action_id, "result_code": code, "before_hash": before, "after_hash": after, "artifact_refs": [v for k, v in state.items() if k.endswith("_uri") and isinstance(v, str)], "budget": self.budget.snapshot(lease.run_id)}
        with self.state.transaction():
            self.execution.assert_current(lease)
            self.state.db.execute("UPDATE extraction_actions SET status='COMPLETED',observation=? WHERE action_id=?", (canonical(observation).decode(), action_id))
            self.state.db.execute("UPDATE extraction_units SET checkpoint=json_set(checkpoint,'$.adaptive',json(?)) WHERE unit_id=?", (canonical(state).decode(), original.unit_id))
            if action == "SPLIT_UNIT" and state.get("split_done"):
                self.state.db.execute("UPDATE extraction_units SET disposition='PASSED' WHERE unit_id=?", (original.unit_id,))
        self.fault("action_committed")
        if code in {"MODEL_OUTCOME_UNKNOWN", "BUDGET_EXHAUSTED", "DEADLINE_EXCEEDED", "INPUT_POLICY_CHANGED"}:
            raise ExtractionError(code)
        return state.get("review_requested") or state.get("split_done", False)

    def _process_unit(self, lease, verified, original):
        state = self._load_state(original)
        row = self.state.one("SELECT checkpoint FROM extraction_units WHERE unit_id=?", (original.unit_id,))
        review_input = json.loads(row["checkpoint"]).get("review_input")
        if review_input:
            effective = self._effective(original, state)
            if "draft_uri" in review_input:
                state.update(review_input, initialized=True, initial_pending=False, ready=False, error_code=None, review_check_pending=True, review_fast_finish=True, review_requested=False, no_progress=0)
            else:
                if state["context_reads"] >= self.profile.config.limits.max_context_reads_per_unit:
                    raise ExtractionError("CONTEXT_READ_LIMIT_EXCEEDED")
                expanded = expand_context(verified, effective, review_input["context_kind"], review_input["block_ids"])
                state.update(effective_uri=self.artifacts.json(expanded.model_dump()), context_reads=state["context_reads"]+1, ready=False, initial_pending=True, review_fast_finish=True, review_requested=False, no_progress=0)
            with self.state.transaction():
                self.execution.assert_current(lease)
                self.state.db.execute("UPDATE extraction_units SET checkpoint=json_remove(json_set(checkpoint,'$.adaptive',json(?)),'$.review_input') WHERE unit_id=?", (canonical(state).decode(), original.unit_id))
        if state.get("review_check_pending"):
            self._check(lease, verified, self._effective(original, state), state)
            state["review_check_pending"] = False
            self._save(lease, original, state)
            self._finish(lease, self._effective(original, state), state)
            return
        if self.state.one("SELECT is_split_parent FROM extraction_units WHERE unit_id=?", (original.unit_id,))["is_split_parent"]:
            if state.get("pending_action"):
                self._execute(lease, verified, original, state, ExtractionDecision.model_validate(state["pending_action"]))
            else:
                self._split(lease, verified, original, state)
                with self.state.transaction():
                    self.execution.assert_current(lease)
                    self.state.db.execute("UPDATE extraction_units SET disposition='PASSED',checkpoint=json_set(checkpoint,'$.adaptive',json(?)) WHERE unit_id=?", (canonical(state).decode(), original.unit_id))
            return
        if not state.get("initialized"):
            unit = original
            if "TABLE" in unit.obligations:
                unit, table = prepare_table(verified, unit)
                state.update(effective_uri=self.artifacts.json(unit.model_dump()), table=table, context_reads=1)
            state["initialized"] = True
            state["initial_pending"] = True
            self._save(lease, original, state)
        unit = self._effective(original, state)
        if state.get("initial_pending"):
            try:
                self._extract(lease, verified, unit, state, "TEXT_STAGED" if self.repository.run(lease.run_id)["variant"] == "EXT-B2-FIXED" else "TABLE_CONTEXT" if state.get("table") else "TEXT_DIRECT")
                self._check(lease, verified, unit, state)
            except ExtractionError as exc:
                if not state.get("draft_id"):
                    last = self.state.one("SELECT attempt_id FROM extraction_attempts WHERE unit_id=? AND kind IN ('EXTRACT','MENTIONS') ORDER BY attempt_no DESC LIMIT 1", (unit.unit_id,))
                    if last:
                        state["draft_id"] = last["attempt_id"]
                self._error(state, exc.code, exc.details)
                if exc.code.startswith("MODEL_") or exc.code in {"BUDGET_EXHAUSTED", "DEADLINE_EXCEEDED"}:
                    self._save(lease, original, state)
                    raise
            state["initial_pending"] = False
            self._save(lease, original, state)
        if state.get("ready") and (state["decisions"] == 0 or state.get("review_fast_finish")):
            self._finish(lease, unit, state)
            return
        if self.repository.run(lease.run_id)["variant"] == "EXT-B2-FIXED":
            self._fixed(lease, verified, original, state)
            return
        if self.repository.run(lease.run_id)["variant"] == "EXT-B1-DIRECT":
            raise ExtractionError(state.get("error_code") or "SEMANTIC_SUPPORT_UNRESOLVED")
        while True:
            if state["no_progress"] >= self.profile.config.limits.no_progress_step_limit:
                raise ExtractionError("NO_PROGRESS")
            decision = self._choose(lease, verified, original, state)
            if self._execute(lease, verified, original, state, decision):
                return

    def _split(self, lease, verified, parent, state):
        existing = self.state.rows("SELECT * FROM extraction_units WHERE run_id=? AND parent_unit_id=? ORDER BY unit_id", (lease.run_id, parent.unit_id))
        if not existing:
            if "TABLE" in parent.obligations:
                raise ExtractionError("ATOMIC_UNIT_TOO_LARGE")
            ranges = []
            cap = self.profile.config.limits.max_source_context_tokens
            for segment in parent.segments:
                if segment.role != "PRIMARY":
                    continue
                source = verified.parsed.text[segment.document_start:segment.document_end]
                starts = [0] + [m.end() for m in re.finditer(r"[。！？!?]\s*|\.\s+", source)]
                if starts[-1] != len(source):
                    starts.append(len(source))
                for left, right in zip(starts, starts[1:]):
                    if right <= left:
                        continue
                    if len(source[left:right].encode("utf-8")) > cap:
                        raise ExtractionError("ATOMIC_UNIT_TOO_LARGE")
                    ranges.append((segment.document_start + left, segment.document_start + right, "PRIMARY", segment.block_id))
            if len(ranges) < 2:
                raise ExtractionError("ATOMIC_UNIT_TOO_LARGE")
            children = []
            for index, source_range in enumerate(ranges):
                source_ranges = [source_range]
                if index and len(verified.parsed.text[ranges[index-1][0]:source_range[1]].encode("utf-8")) + 2 <= cap:
                    previous = ranges[index-1]
                    source_ranges.append((previous[0], previous[1], "CONTEXT", previous[3]))
                child = assemble(verified, parent, source_ranges)
                key = digest([parent.unit_key, source_range])
                child = child.model_copy(update={"unit_id": "unit_" + digest([lease.run_id, key])[:32], "unit_key": key, "parent_unit_id": parent.unit_id})
                children.append(child)
            with self.state.transaction():
                self.execution.assert_current(lease)
                self.state.db.execute("UPDATE extraction_units SET is_split_parent=1,checkpoint=json_set(checkpoint,'$.child_inventory_hash',?) WHERE unit_id=?", (digest([c.model_dump() for c in sorted(children, key=lambda c: c.unit_id)]), parent.unit_id))
                for child in children:
                    self.state.db.execute("INSERT INTO extraction_units(unit_id,run_id,unit_key,parent_unit_id,payload) VALUES(?,?,?,?,?)", (child.unit_id, lease.run_id, child.unit_key, parent.unit_id, canonical(child.model_dump()).decode()))
            existing = self.state.rows("SELECT * FROM extraction_units WHERE run_id=? AND parent_unit_id=? ORDER BY unit_id", (lease.run_id, parent.unit_id))
        for row in existing:
            if row["disposition"] == "PENDING":
                self._process_unit(lease, verified, ExtractionUnit.model_validate_json(row["payload"]))
        remaining = self.state.one("SELECT COUNT(*) AS n FROM extraction_units WHERE parent_unit_id=? AND disposition NOT IN ('PASSED','EMPTY_VALID')", (parent.unit_id,))["n"]
        if remaining:
            raise ExtractionError("CHILD_COVERAGE_INCOMPLETE")
        state["split_done"] = True
        self.fault("split_children_finished")

    def _validate_inventory(self, verified, rows, run):
        from .intake import covers
        by_id = {r["unit_id"]: r for r in rows}
        for row in rows:
            if row["parent_unit_id"] and row["parent_unit_id"] not in by_id:
                raise ExtractionError("INPUT_MAPPING_INVALID")
            if not row["is_split_parent"]:
                continue
            children = [r for r in rows if r["parent_unit_id"] == row["unit_id"]]
            checkpoint = json.loads(row["checkpoint"])
            if not children or digest([json.loads(c["payload"]) for c in children]) != checkpoint["child_inventory_hash"]:
                raise ExtractionError("UNIT_INVENTORY_CHANGED")
            parent = ExtractionUnit.model_validate_json(row["payload"])
            expected = [(s.document_start, s.document_end) for s in parent.segments if s.role == "PRIMARY"]
            actual = sorted((s.document_start, s.document_end) for child in children for s in ExtractionUnit.model_validate_json(child["payload"]).segments if s.role == "PRIMARY")
            if sum(b-a for a,b in actual) != sum(b-a for a,b in expected) or any(left[1] > right[0] for left,right in zip(actual,actual[1:])) or any(not covers(actual,a,b) for a,b in expected) or any(not covers(expected,a,b) for a,b in actual):
                raise ExtractionError("CHILD_COVERAGE_INCOMPLETE")
