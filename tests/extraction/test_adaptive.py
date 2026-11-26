import json
from dataclasses import replace

import httpx
import pytest

from medevolve.extraction.adaptive import AdaptiveRuntime
from medevolve.extraction.context import prepare_table, range_id
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.models import ExtractionUnit
from medevolve.extraction.reporting import replay, verify_result
from .provider_double import ProviderDouble, prose_input
from .support import prepared
import tests.support.environment as environment


class AdaptiveDouble(ProviderDouble):
    def handle(self, request):
        if request.method == "POST":
            body = json.loads(request.content)
            self.current_prompt = body["messages"][0]["content"]
            if "tools" in body:
                self.requests.append(request)
                self.posts.append(body)
                observation = json.loads(body["messages"][-1]["content"])
                unit = observation["unit"]["unit_id"]
                error = observation.get("error_code")
                if self.mode == "outside":
                    action, args = "GET_CONTEXT", {"unit_id": "different_document", "context_kind": "PREVIOUS_PARAGRAPH", "block_ids": ["outside"]}
                elif self.mode == "early_finish":
                    action, args = "FINISH_UNIT", {"unit_id": unit, "report_id": "invented", "disposition": "PASSED"}
                elif self.mode in {"split", "split_child_review", "split_child_rule_stop"} and error == "CONTEXT_LIMIT_EXCEEDED":
                    action, args = "SPLIT_UNIT", {"unit_id": unit}
                elif self.mode == "split_child_review" and error:
                    action, args = "REQUEST_REVIEW", {"reason_code": error, "unresolved_ids": [unit], "artifact_refs": []}
                elif observation["ready"]:
                    action, args = "FINISH_UNIT", {"unit_id": unit, "report_id": observation["ready_report_id"], "disposition": "PASSED"}
                elif error:
                    action, args = "REPAIR_RECORDS", {"draft_id": observation["draft_id"], "error_report_id": observation["error_report_id"], "target_record_ids": observation["record_ids"]}
                else:
                    action, args = "CHECK_RECORDS", {"draft_id": observation["draft_id"]}
                arguments = {"action": action, "arguments": args, "reason_code": "FIXTURE_FEEDBACK", "decision_summary": "Resolve the measured error", "expected_postcondition": "Pass gates or review"}
                return httpx.Response(200, json={"model": self.profile.config.backend.model_id, "provider": self.profile.config.backend.provider, "usage": {"total_tokens": 100, "cost": 0.000001}, "choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "fixture-tool", "type": "function", "function": {"name": "take_extraction_action", "arguments": json.dumps(arguments)}}]}}]})
        return super().handle(request)

    def draft(self, payload):
        value = super().draft(payload)
        mention_pass = "local abbreviation/coreference links only" in getattr(self, "current_prompt", "")
        repair = "Repair ONLY" in getattr(self, "current_prompt", "")
        if mention_pass:
            value["claims"] = []
        elif (self.mode in {"omit_population", "outside", "early_finish", "split_child_review"} and not repair) or self.mode == "split_child_rule_stop":
            for claim in value["claims"]:  # split_child_rule_stop: the repair fails the same way (REPEATED_FAILURE)
                claim["qualifiers"] = []
        return value

    def check(self, payload):
        result = super().check(payload)
        for verdict in result["verdicts"]:
            verdict["evidence"] = [{"quote": s["text"], "block_id": s["block_id"], "range_id": s["range_id"], "left_context": None, "right_context": None} for s in payload["segments"]]
        return result


@pytest.mark.parametrize('variant',['EXT-B2-FIXED','EXT-FULL'])
def test_repair_receives_record_specific_semantic_diagnosis(lab,monkeypatch,variant):
    _,repository,profile,base = prose_input(lab,monkeypatch)
    run = repository.enqueue_version(base['document_version_id'],profile,variant=variant)
    provider = AdaptiveDouble(profile)
    original_draft,original_check = provider.draft,provider.check
    def draft(payload):
        value = original_draft(payload)
        mention_pass = 'local abbreviation/coreference links only' in provider.current_prompt
        if value['claims'] and not mention_pass and not payload.get('semantic_feedback'):
            value['descriptions'] = [{'description_id':'bad_description','subject_mention_id':value['mentions'][0]['mention_id'],'source':value['claims'][0]['evidence'][0]['source'],'description_type':'DEFINITION'}]
        return value
    def check(payload):
        value = original_check(payload)
        descriptions = {d['description_candidate_id'] for d in payload['records']['descriptions']}
        for verdict in value['verdicts']:
            if verdict['record_id'] in descriptions:
                verdict.update(verdict='UNSUPPORTED',reason_code='DESCRIPTION_TYPE_MISMATCH')
        return value
    provider.draft,provider.check = draft,check
    report = AdaptiveRuntime(repository,profile,provider.backend).run(run['run_id'])
    assert report['status'] == 'COMPLETED',report
    repairs = [json.loads(b['messages'][-1]['content']) for b in provider.posts if 'Repair ONLY' in b['messages'][0]['content']]
    assert len(repairs) == 1
    assert repairs[0]['gate_report']['details']['verdict']['reason_code'] == 'DESCRIPTION_TYPE_MISMATCH'
    assert repairs[0]['semantic_feedback']['records']['descriptions']


@pytest.mark.parametrize("variant", ["EXT-B2-FIXED", "EXT-FULL"])
def test_feedback_repairs_dropped_population_and_commits(lab, monkeypatch, variant):
    pipeline, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant=variant)
    provider = AdaptiveDouble(profile, mode="omit_population")
    result = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    actual = verify_result(repository, run["run_id"], profile)
    assert actual.claims[0].qualifiers[0].surface == "trẻ em"
    assert replay(repository, run["run_id"], profile)["reduce_replayed"]
    assert pipeline.state.rows("SELECT * FROM extraction_attempts WHERE run_id=? AND kind='REPAIR'", (run["run_id"],))
    if variant == "EXT-FULL":
        actions = pipeline.state.rows("SELECT * FROM extraction_actions WHERE run_id=?", (run["run_id"],))
        assert all(a["status"] == "COMPLETED" for a in actions)
        # One controller step: the repair. Its draft is resolved and checked, and the passing unit finished,
        # by the runtime (no CHECK_RECORDS / FINISH_UNIT decision, no model call for them).
        assert [json.loads(a["decision"])["action"] for a in actions] == ["REPAIR_RECORDS"]
        unit = json.loads(actions[0]["decision"])["arguments"].get("unit_id") or pipeline.state.one("SELECT unit_id FROM extraction_attempts WHERE kind='REPAIR' AND run_id=?", (run["run_id"],))["unit_id"]
        kinds = [r["kind"] for r in pipeline.state.rows("SELECT kind FROM extraction_attempts WHERE run_id=? AND unit_id=? ORDER BY attempt_no", (run["run_id"], unit))]
        assert kinds == ["EXTRACT", "CONTROL", "REPAIR", "CHECK"]  # the first draft failed a rule gate: no CHECK for it
        assert result["agentic_success"] is False  # Mock provider is not real-agent evidence.


@pytest.mark.parametrize("mode", ["outside", "early_finish"])
def test_controller_cannot_escape_scope_or_finish_early(lab, monkeypatch, mode):
    pipeline, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile, mode=mode)
    result = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED"
    assert not pipeline.state.rows("SELECT * FROM extraction_results WHERE run_id=?", (run["run_id"],))
    assert len([b for b in provider.posts if "tools" in b]) <= profile.config.limits.max_adaptive_decisions_per_unit


def test_agent_crash_after_action_commit_resumes_same_effect(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile, mode="omit_population")
    triggered = False
    def crash(point):
        nonlocal triggered
        if point == "action_committed" and not triggered:
            triggered = True
            raise RuntimeError("action crash")
    with pytest.raises(RuntimeError):
        AdaptiveRuntime(repository, profile, provider.backend, fault=crash).run(run["run_id"])
    result = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    assert len(repository.state.rows("SELECT * FROM extraction_attempts WHERE run_id=? AND kind='REPAIR'", (run["run_id"],))) == 1


@pytest.mark.parametrize("crash_before_parent_commit", [False, True])
def test_split_inventory_covers_primary_without_duplicate_ownership(lab, monkeypatch, crash_before_parent_commit):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    limits = profile.config.limits.model_copy(update={"target_source_context_tokens": 160, "max_source_context_tokens": 160})
    profile = replace(profile, config=profile.config.model_copy(update={"limits": limits}))
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile, mode="split")
    if crash_before_parent_commit:
        def crash(point):
            if point == "split_children_finished":
                raise RuntimeError("split parent crash")
        with pytest.raises(RuntimeError, match="split parent crash"):
            AdaptiveRuntime(repository, profile, provider.backend, fault=crash).run(run["run_id"])
        resumed_units = {r["unit_id"] for r in repository.units(run["run_id"]) if r["is_split_parent"] or r["parent_unit_id"]}
        def split_calls():
            payloads = [json.loads(body["messages"][-1]["content"]) for body in provider.posts]
            return sum((p.get("unit_id") or p.get("unit", {}).get("unit_id")) in resumed_units for p in payloads)
        calls = split_calls()
    result = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    rows = repository.units(run["run_id"])
    assert any(r["is_split_parent"] for r in rows)
    assert any(r["parent_unit_id"] for r in rows)
    assert verify_result(repository, run["run_id"], profile).coverage.required_units == sum(not r["is_split_parent"] for r in rows)
    assert replay(repository, run["run_id"], profile)["gates_replayed"] == sum(not r["is_split_parent"] for r in rows)
    if crash_before_parent_commit:
        assert split_calls() == calls


@pytest.mark.parametrize("mode", ["split_child_review", "split_child_rule_stop"])
def test_split_child_in_review_keeps_the_task_on_the_child(lab, monkeypatch, mode):
    """v7 (decision-log 2026-11-26): a child that ends in review gets the task itself; the parent waits
    (PENDING, no further controller call) and settles without a model call once the child is corrected.
    Before, the child's error reached the parent's SPLIT action and the parent's controller requested review
    on its own pre-split draft: a task on a split parent that no reviewer could resolve."""
    from medevolve.extraction.review import ReviewDecision, decide, task_view

    _, repository, profile, base = prose_input(lab, monkeypatch)
    limits = profile.config.limits.model_copy(update={"target_source_context_tokens": 160, "max_source_context_tokens": 160})
    profile = replace(profile, config=profile.config.model_copy(update={"limits": limits}))
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    # split_child_review: the child's controller requests review; split_child_rule_stop: the child's repair
    # fails as its first draft did and the runtime sends it to review by rule (an exception, as on the zh run).
    provider = AdaptiveDouble(profile, mode=mode)
    result = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED", result

    rows = {r["unit_id"]: r for r in repository.units(run["run_id"])}
    parents = [r for r in rows.values() if r["is_split_parent"]]
    assert parents and all(r["disposition"] == "PENDING" for r in parents)
    tasks = repository.state.rows("SELECT task_id FROM extraction_review_tasks WHERE run_id=? AND status='OPEN'", (run["run_id"],))
    assert tasks
    views = [task_view(repository, t["task_id"], profile) for t in tasks]
    assert all(not rows[v["unit_id"]]["is_split_parent"] and rows[v["unit_id"]]["parent_unit_id"] for v in views)
    # The parent's controller decided the split and nothing after it.
    parent_controls = repository.state.rows("SELECT attempt_id FROM extraction_attempts WHERE run_id=? AND kind='CONTROL' AND unit_id IN (%s)" % ",".join("?" * len(parents)), (run["run_id"], *[p["unit_id"] for p in parents]))
    assert len(parent_controls) == len(parents)

    calls = len(provider.posts)
    for view in views:
        decision = ReviewDecision(expected_revision=int(view["revision"]), reviewed_artifact_hash=view["reviewed_artifact_hash"],
                                  actor="fixture-reviewer", decision="CORRECT_EXTRACTION", draft=view["draft"], reason="draft accepted")
        status = decide(repository, view["task_id"], decision, profile)["run_status"]
    assert status == "COMPLETED"
    assert len(provider.posts) == calls  # settling the parent and committing called no model
    assert all(r["disposition"] in {"PASSED", "EMPTY_VALID"} for r in repository.units(run["run_id"]))
    verify_result(repository, run["run_id"], profile)


def test_simple_table_has_exact_cell_locators_and_no_joined_cell_quote(lab):
    pipeline, event, profile, verified, repository = prepared(lab)
    run = repository.enqueue_version(event["document_version_id"], profile, variant="EXT-FULL")
    unit = next(ExtractionUnit.model_validate_json(r["payload"]) for r in repository.units(run["run_id"]) if "TABLE" in json.loads(r["payload"])["obligations"])
    mapped, table = prepare_table(verified, unit)
    assert table["cells"] and len(mapped.segments) == 4
    from medevolve.extraction.grounding import evidence_for, resolve_quote
    from medevolve.extraction.models import QuoteHint
    segment = next(s for s in mapped.segments if "≥ 5" in verified.parsed.text[s.document_start:s.document_end])
    span = evidence_for(verified, mapped, QuoteHint(quote="≥ 5", range_id=range_id(mapped, segment)))
    assert span.raw_locators[0].type == "TABLE_CELL"
    same = evidence_for(verified,mapped,QuoteHint(quote="≥ 5",range_id=range_id(mapped,segment),left_context="wrong header",right_context="other cell"))
    assert (same.start_char,same.end_char) == (span.start_char,span.end_char)
    assert table['cells'][0]['source_hint']['range_id']
    with pytest.raises(ExtractionError, match="EVIDENCE_NOT_FOUND"):
        resolve_quote(verified, mapped, QuoteHint(quote="≥ 5 | µg/mL"))


def test_native_review_keeps_model_reason_without_redundant_top_level_copy(lab,monkeypatch):
    from medevolve.extraction.models import ControllerDraft
    _,_,profile,_ = prose_input(lab,monkeypatch)
    provider = AdaptiveDouble(profile)
    provider.backend.preflight()
    value = {'action':'REQUEST_REVIEW','arguments':{'reason_code':'UNSUPPORTED_EXTRACTION','unresolved_ids':['claim_1'],'artifact_refs':[]},'decision_summary':'Evidence remains unresolved','expected_postcondition':'A review task is created'}
    response = {'http_status':200,'model':profile.config.backend.model_id,'provider':profile.config.backend.provider,'finish_reason':'tool_calls','tool_calls':[{'function':{'name':'take_extraction_action','arguments':json.dumps(value)}}]}
    assert provider.backend.decode(response,ControllerDraft).reason_code == 'UNSUPPORTED_EXTRACTION'
    del value['arguments']['reason_code']
    response['tool_calls'][0]['function']['arguments'] = json.dumps(value)
    with pytest.raises(ExtractionError,match='INVALID_MODEL_ACTION'):
        provider.backend.decode(response,ControllerDraft)


@pytest.mark.parametrize("failure", [None, "population", "cross_row"])
def test_table_end_to_end_preserves_row_population_and_cell_evidence(lab, monkeypatch, failure):
    env, pipeline, _, _ = lab
    source, adapter = env.setup(pipeline, "zh")
    monkeypatch.setattr(env, "setup", lambda *_: (source, adapter))
    original = environment.article
    table = '<table><tr><th>药物</th><th>治疗对象</th><th>适用人群</th></tr><tr><td>药物甲</td><td>疾病乙</td><td>儿童</td></tr><tr><td>药物丙</td><td>疾病丁</td><td>成人</td></tr></table>'
    import re
    monkeypatch.setattr(environment, "article", lambda *args, **kwargs: re.sub(r"<table>.*?</table>", table, original(*args, **kwargs)))
    pipeline, event, profile, _, repository = prepared(lab, "zh")
    run = repository.enqueue_version(event["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile, mode="early_finish" if failure else "normal")
    original_draft = provider.draft
    def draft(payload):
        segments = payload["segments"]
        if not any(s["text"] == "药物甲" for s in segments):
            return original_draft(payload)
        def hint(quote):
            segment = next(s for s in segments if s["text"] == quote)
            return {"quote": quote, "block_id": segment["block_id"], "range_id": segment["range_id"]}
        mentions = [{"mention_id": key, "source": hint(text), "entity_type": kind, "language": "zh"} for key,text,kind in [("drug","药物甲","DRUG_OR_CHEMICAL"),("disease","疾病丁" if failure == "cross_row" else "疾病乙","DISEASE_OR_SYNDROME")]]
        return {"schema_version":"1.0", "mentions":mentions, "mention_links":[], "descriptions":[], "claims":[{"claim_id":"table_claim", "subject_mention_id":"drug", "object_mention_id":"disease", "predicate":"TREATMENT_CONTEXT", "polarity":"POSITIVE", "modality":"ASSERTED", "statement_kind":"DESCRIPTIVE", "relation_surface":"治疗对象", "evidence":[{"source":hint("治疗对象"),"field_path":"predicate","role":"RELATION_CUE","stance":"SUPPORTS"}], "qualifiers":[] if failure == "population" else [{"type":"POPULATION","source":hint("儿童"),"applies_to":"CLAIM"}], "attribution":"DOCUMENT_AUTHOR", "author_stance":"ASSERTS", "citation_refs":[], "uncertainty_notes":[]}], "uncertainty_notes":[], "empty_reason":None}
    provider.draft = draft
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    if failure:
        assert report["status"] == "REVIEW_REQUIRED", report
        assert not pipeline.state.rows("SELECT * FROM extraction_results")
    else:
        assert report["status"] == "COMPLETED", report
        result = verify_result(repository, run["run_id"], profile)
        claim = next(c for c in result.claims if c.predicate == "TREATMENT_CONTEXT")
        assert claim.qualifiers[0].surface == "儿童"
        linked_ids = {e.evidence_id for e in claim.evidence_links}
        assert all(e.raw_locators[0].type == "TABLE_CELL" for e in result.evidence_spans if e.evidence_id in linked_ids)
        assert replay(repository, run["run_id"], profile)["verified"]
