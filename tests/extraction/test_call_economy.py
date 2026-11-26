"""Module 2 spends model calls only where a model decision is needed (decision-log 2026-11-26).

Measured on 9router (2026-11-25/26, 9 EXT-FULL runs, 209 calls): 52 % were controller calls, about half
of them for steps with one legal outcome (resolve, check a new draft, finish a passing unit, review once
nothing is left); EVIDENCE_FIELD_INVALID repeated because the gate named neither record nor field.
"""
import copy
import json
from dataclasses import replace

import pytest

from medevolve.extraction.adaptive import AdaptiveRuntime
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.gates import canonicalize
from medevolve.extraction.intake import verify_input
from medevolve.extraction.models import ExtractionDraft, ExtractionUnit
from .provider_double import ProviderDouble, prose_input
from .test_adaptive import AdaptiveDouble


def _target_unit(repository, profile, run):
    verified = verify_input(repository.state, repository.artifacts, json.loads(run["input_snapshot"])["event"], profile)
    runtime = AdaptiveRuntime(repository, profile, None)
    for row in repository.units(run["run_id"]):
        unit = ExtractionUnit.model_validate_json(row["payload"])
        view = {**runtime._source_view(verified, unit)}
        if any("😀" in s["text"] for s in view["segments"]):
            return verified, unit, view
    raise AssertionError("fixture unit missing")


def _calls(repository, run_id, kind=None):
    rows = repository.state.rows("SELECT kind FROM extraction_attempts WHERE run_id=? ORDER BY attempt_no", (run_id,))
    return [r["kind"] for r in rows if kind is None or r["kind"] == kind]


def test_gate_names_every_failing_record_and_rewrites_only_unambiguous_field_paths(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    verified, unit, view = _target_unit(repository, profile, run)
    value = ProviderDouble(profile).draft(view)
    good = value["claims"][0]
    good["evidence"][0]["field_path"] = "claims[0].predicate"  # names the claim's own field: rewritten
    no_field = copy.deepcopy(good) | {"claim_id": "claim_2"}
    no_field["evidence"][0]["field_path"] = "relation_surface"  # names no evidence field: still invalid
    no_cue = copy.deepcopy(good) | {"claim_id": "claim_3"}
    no_cue["evidence"] = no_cue["evidence"][:1]  # POSSIBLE without its modality cue
    value["claims"] = [good, no_field, no_cue]
    with pytest.raises(ExtractionError) as error:
        canonicalize(ExtractionDraft.model_validate(value), verified, unit, run["run_id"], profile)
    assert error.value.code == "EVIDENCE_FIELD_INVALID"  # the first failing record, as a fail-fast gate
    errors = {e["record_id"]: e for e in error.value.details["errors"]}
    assert set(errors) == {"claim_2", "claim_3"}
    assert errors["claim_2"]["details"]["invalid"] == [{"evidence_index": 0, "field_path": "relation_surface", "role": "RELATION_CUE"}]
    assert "predicate" in errors["claim_2"]["details"]["allowed"]
    assert errors["claim_3"] == {"record_kind": "claim", "record_id": "claim_3", "code": "ASSERTION_EVIDENCE_MISSING", "details": {"missing": ["modality/MODALITY_CUE"]}}

    value["claims"] = [good]
    notes = []
    records = canonicalize(ExtractionDraft.model_validate(value), verified, unit, run["run_id"], profile, notes=notes)
    assert notes == [{"code": "FIELD_PATH_NORMALIZED", "claim_id": "claim_1", "evidence_index": 0, "from": "claims[0].predicate", "to": "predicate"}]
    assert ("predicate", "RELATION_CUE") in {(l.field_path, l.role) for l in records.claims[0].evidence_links}


def test_same_failure_after_a_repair_goes_to_review_without_another_controller_call(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile)
    original = provider.draft

    def draft(payload):  # the model keeps citing a non-field, repair or not
        value = original(payload)
        for claim in value["claims"]:
            claim["evidence"][0]["field_path"] = "relation_surface"
        return value
    provider.draft = draft
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "REVIEW_REQUIRED"
    # Before: CONTROL + REPAIR twice, then a third CONTROL refused by the repair limit (5 calls after EXTRACT).
    assert _calls(repository, run["run_id"], "CONTROL") == ["CONTROL"]
    assert _calls(repository, run["run_id"], "REPAIR") == ["REPAIR"]
    repair = json.loads(next(b for b in provider.posts if "Repair ONLY" in b["messages"][0]["content"])["messages"][-1]["content"])
    assert repair["gate_report"]["details"]["errors"][0]["details"]["invalid"][0]["field_path"] == "relation_surface"
    observation = json.loads(next(b for b in provider.posts if "tools" in b)["messages"][-1]["content"])
    assert observation["error_record_ids"] == ["claim_1"]  # the controller is told which record to repair
    task = repository.state.one("SELECT reason FROM extraction_review_tasks WHERE run_id=?", (run["run_id"],))
    assert task["reason"] == "EVIDENCE_FIELD_INVALID"  # the reviewer sees the unresolved gate error


def test_unit_call_allowance_stops_before_a_controller_call(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    limits = profile.config.limits.model_copy(update={"max_model_calls_per_unit": 2})
    profile = replace(profile, config=profile.config.model_copy(update={"limits": limits}))
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile, mode="unsupported")  # EXTRACT + CHECK, checker rejects every record
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "REVIEW_REQUIRED"
    assert not _calls(repository, run["run_id"], "CONTROL")
    assert repository.state.one("SELECT reason FROM extraction_review_tasks WHERE run_id=?", (run["run_id"],))["reason"] == "UNSUPPORTED_EXTRACTION"


def test_unset_call_limits_keep_the_profile_hash(lab, monkeypatch):
    _, _, profile, _ = prose_input(lab, monkeypatch)
    assert "max_model_calls_per_unit" not in profile.snapshot["config"]["limits"]
    limited = replace(profile, config=profile.config.model_copy(update={"limits": profile.config.limits.model_copy(update={"max_model_calls_per_unit": 8})}))
    assert limited.snapshot["config"]["limits"]["max_model_calls_per_unit"] == 8 and limited.profile_hash != profile.profile_hash


def test_admission_uses_the_variant_estimate(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    pending = None
    probe = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    pending = len(repository.units(probe["run_id"]))
    # Enough for EXTRACT + CHECK per unit (the old estimate), not for the EXT-FULL estimate of 3.
    limits = profile.config.limits.model_copy(update={"max_model_calls_per_run": 2 * pending})
    profile = replace(profile, config=profile.config.model_copy(update={"limits": limits}))
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile)
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["checkpoint"]["stop_reason"] == "BUDGET_ADMISSION_DENIED"
    assert not [b for b in provider.posts]


def test_fixed_repair_targets_the_failing_record_and_its_mentions(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-B2-FIXED")
    provider = AdaptiveDouble(profile)
    original = provider.draft

    def draft(payload):  # first draft cites a non-field; the repair fixes it
        value = original(payload)
        if not payload.get("gate_report"):
            for claim in value["claims"]:
                claim["evidence"][0]["field_path"] = "relation_surface"
        return value
    provider.draft = draft
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "COMPLETED", report
    (repair,) = [json.loads(b["messages"][-1]["content"]) for b in provider.posts if "Repair ONLY" in b["messages"][0]["content"]]
    assert repair["target_record_ids"] == ["mention_0", "mention_1", "claim_1"]  # not mention_2 (the qualifier's)


def test_reprocess_replays_a_repair(lab, monkeypatch):
    """REPAIR cites error_report_id (`gate_…`, a digest over run-derived IDs): blanked like them, so a
    reprocess of a repaired unit replays the repair instead of paying for it again."""
    _, repository, profile, base = prose_input(lab, monkeypatch)
    first = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-B2-FIXED")
    provider = AdaptiveDouble(profile, mode="omit_population")
    assert AdaptiveRuntime(repository, profile, provider.backend).run(first["run_id"])["status"] == "COMPLETED"
    assert _calls(repository, first["run_id"], "REPAIR")
    second = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-B2-FIXED", generation=1, parent_run_id=first["run_id"])
    with repository.state.transaction():
        repository.state.db.execute("UPDATE extraction_runs SET checkpoint=json_set(checkpoint,'$.reuse_lineage',json('true')) WHERE run_id=?", (second["run_id"],))
    replay = AdaptiveDouble(profile, mode="omit_population")
    assert AdaptiveRuntime(repository, profile, replay.backend).run(second["run_id"])["status"] == "COMPLETED"
    assert replay.posts == []
    statuses = {r["kind"]: r["accounting_status"] for r in repository.state.rows("SELECT kind,accounting_status FROM extraction_attempts WHERE run_id=?", (second["run_id"],))}
    assert statuses["REPAIR"] == "REUSED"


# v5 (decision-log 2026-11-26): a checker omission is completed, not repaired; SPLIT_UNIT cuts at paragraphs;
# controller history is per unit. Live run ext_c44d… (model bio): the checker judged only the claims.

class OmittingChecker(AdaptiveDouble):
    """First support check of a unit judges only its claims (mention/link records skipped)."""
    def __init__(self, *args, complete=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.complete, self.completions = complete, []

    def check(self, payload):
        result = super().check(payload)
        if "already_checked_record_ids" in payload:
            self.completions.append(payload)
            if not self.complete:
                result["verdicts"] = []
            return result
        claims = {c["claim_candidate_id"] for c in payload["records"]["claims"]}
        if claims:
            result["verdicts"] = [v for v in result["verdicts"] if v["record_id"] in claims]
        return result


def test_checker_omission_is_completed_by_one_check_and_replays(lab, monkeypatch):
    from medevolve.extraction.reporting import replay, verify_result
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = OmittingChecker(profile)
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "COMPLETED", report
    assert not _calls(repository, run["run_id"], "CONTROL")  # no controller step, no repair
    (completion,) = provider.completions
    claims = {c["claim_candidate_id"] for c in completion["records"]["claims"]}
    assert completion["record_ids"] and not claims & set(completion["record_ids"])  # only what was missing
    assert set(completion["already_checked_record_ids"]) == claims
    output = repository.state.one("SELECT gate_report_uri FROM extraction_unit_outputs WHERE run_id=? AND check_attempt_id IN (SELECT attempt_id FROM extraction_attempts WHERE parent_attempt_id IS NOT NULL AND kind='CHECK')", (run["run_id"],))
    assert len(repository.artifacts.load(output["gate_report_uri"])["check_attempt_ids"]) == 2
    assert verify_result(repository, run["run_id"], profile).claims
    assert replay(repository, run["run_id"], profile)["verified"]


def test_incomplete_check_names_the_missing_records(lab, monkeypatch):
    from medevolve.extraction.gates import check_semantics
    from medevolve.extraction.models import SupportCheck
    _, repository, profile, run = prose_input(lab, monkeypatch)
    verified, unit, view = _target_unit(repository, profile, run)
    records = canonicalize(ExtractionDraft.model_validate(ProviderDouble(profile).draft(view)), verified, unit, run["run_id"], profile)
    claim_ids = [c.claim_candidate_id for c in records.claims]
    check = SupportCheck(unit_id=unit.unit_id, coverage_complete=True, empty_supported=False, uncertainty_notes=[],
                         verdicts=[{"record_id": i, "verdict": "SUPPORTED", "reason_code": "X", "evidence": []} for i in [*claim_ids, "invented"]])
    with pytest.raises(ExtractionError) as error:
        check_semantics(check, records, verified, unit)
    assert error.value.code == "CHECKER_REFERENCES_INVALID"
    assert error.value.details["missing"] == [i for i in records.record_ids() if i not in claim_ids]
    assert error.value.details["unexpected"] == ["invented"] and error.value.details["unit_id_matches"]


def test_second_omission_is_not_completed_again(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = OmittingChecker(profile, complete=False)
    AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    unit = repository.state.one("SELECT unit_id FROM extraction_attempts WHERE run_id=? AND parent_attempt_id IS NOT NULL AND kind='CHECK'", (run["run_id"],))["unit_id"]
    kinds = [r["kind"] for r in repository.state.rows("SELECT kind FROM extraction_attempts WHERE run_id=? AND unit_id=? ORDER BY attempt_no", (run["run_id"], unit))]
    assert kinds[:3] == ["EXTRACT", "CHECK", "CHECK"]  # one completion per check, never a loop
    assert all(len(p["already_checked_record_ids"]) > 0 for p in provider.completions)


def test_controller_sees_only_its_own_units_history(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")

    class FirstCheckFails(AdaptiveDouble):  # every unit: first check incomplete -> one REPAIR_RECORDS step
        seen = set()

        def check(self, payload):
            result = super().check(payload)
            if payload["unit_id"] not in self.seen:
                self.seen.add(payload["unit_id"])
                result["coverage_complete"] = False
            return result
    provider = FirstCheckFails(profile)
    AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    controls = [b for b in provider.posts if "tools" in b]
    assert len(controls) >= 2
    # Before v5, REPAIR_RECORDS (no unit_id argument) of one unit was replayed into the next unit's prompt.
    assert not any("previous_action" in m["content"] for b in controls for m in b["messages"][1:-1])


def _paragraphs(*texts):
    from types import SimpleNamespace
    text, segments = "", []
    for index, value in enumerate(texts):
        if text:
            text += "\n\n"
        segments.append(SimpleNamespace(role="PRIMARY", document_start=len(text), document_end=len(text) + len(value), block_id=f"b{index}"))
        text += value
    return SimpleNamespace(parsed=SimpleNamespace(text=text)), SimpleNamespace(segments=segments)


def test_split_cuts_paragraphs_into_the_fewest_children():
    from medevolve.extraction.adaptive import split_groups
    verified, parent = _paragraphs("感染此病。类丹毒可导致皮疹。", "医生诊断类丹毒。", "感染可使用抗生素治疗。（另见细菌概述。）", "丹毒丝菌常见。")
    groups = split_groups(verified, parent, 1800)
    assert len(groups) == 2  # before v5: one child per sentence (7)
    assert all((start, end) in {(s.document_start, s.document_end) for s in parent.segments} for g in groups for start, end, *_ in g)


def test_split_of_one_paragraph_never_cuts_inside_brackets():
    from medevolve.extraction.adaptive import sentence_pieces, split_groups
    verified, parent = _paragraphs("感染可使用抗生素进行有效治疗。（另见细菌概述。）丹毒丝菌是一种细菌。")
    pieces = [verified.parsed.text[a:b] for a, b, *_ in sentence_pieces(verified, (0, len(verified.parsed.text), "PRIMARY", "b0"))]
    assert pieces == ["感染可使用抗生素进行有效治疗。", "（另见细菌概述。）", "丹毒丝菌是一种细菌。"]
    assert len(split_groups(verified, parent, 1800)) == 2
    with pytest.raises(ExtractionError, match="ATOMIC_UNIT_TOO_LARGE"):
        split_groups(*_paragraphs("一句话。"), 1800)


def test_checker_does_not_see_an_empty_reason_next_to_records(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile)
    original_draft, original_check, seen = provider.draft, provider.check, []

    def draft(payload):  # records plus an empty_reason, as model bio wrote for a mention-only unit
        value = original_draft(payload)
        if value["mentions"]:
            value["empty_reason"] = "NO_SUPPORTED_RELATION"
        return value

    def check(payload):
        seen.append((bool(payload["record_ids"]), payload["empty_reason"]))
        return original_check(payload)
    provider.draft, provider.check = draft, check
    assert AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "COMPLETED"
    assert (True, None) in seen and (True, "NO_SUPPORTED_RELATION") not in seen
    assert all(reason for has_records, reason in seen if not has_records)  # an empty draft keeps its reason


class CanonicalTargets(AdaptiveDouble):
    """Controller that repairs the record IDs it reads in the gate report's verdicts (canonical c_…)."""
    def handle(self, request):
        import httpx
        if request.method == "POST":
            body = json.loads(request.content)
            observation = json.loads(body["messages"][-1]["content"]) if "tools" in body else {}
            verdicts = (observation.get("gate_report") or {}).get("details", {}).get("verdicts")
            if verdicts:
                self.requests.append(request)
                self.posts.append(body)
                self.observations.append(observation)
                arguments = {"action": "REPAIR_RECORDS", "arguments": {"draft_id": observation["draft_id"], "error_report_id": observation["error_report_id"], "target_record_ids": [v["record_id"] for v in verdicts]}, "reason_code": "FIXTURE", "decision_summary": "Repair the unsupported claim", "expected_postcondition": "Pass"}
                return httpx.Response(200, json={"model": self.profile.config.backend.model_id, "provider": self.profile.config.backend.provider, "usage": {"total_tokens": 100, "cost": 0.000001}, "choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "fixture-tool", "type": "function", "function": {"name": "take_extraction_action", "arguments": json.dumps(arguments)}}]}}]})
        return super().handle(request)


def test_unsupported_verdict_names_the_draft_record_and_a_canonical_target_is_accepted(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = CanonicalTargets(profile)
    provider.observations = []
    original_check, checks = provider.check, []

    def check(payload):
        value = original_check(payload)
        claims = {c["claim_candidate_id"] for c in payload["records"]["claims"]}
        if claims and not checks:
            for verdict in value["verdicts"]:
                if verdict["record_id"] in claims:
                    verdict.update(verdict="UNSUPPORTED", reason_code="NO_DIRECT_SUPPORT", evidence=[])
        if claims:
            checks.append(payload)
        return value
    provider.check = check
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "COMPLETED", report  # before v5: ACTION_SCOPE_DENIED -> review
    (observation,) = provider.observations
    assert observation["error_record_ids"] == ["claim_1"]
    (repair,) = [json.loads(b["messages"][-1]["content"]) for b in provider.posts if "Repair ONLY" in b["messages"][0]["content"]]
    assert "claim_1" in repair["target_record_ids"]


def test_schema_failure_names_the_fields_for_the_repair(lab, monkeypatch):
    _, repository, profile, base = prose_input(lab, monkeypatch)
    run = repository.enqueue_version(base["document_version_id"], profile, variant="EXT-FULL")
    provider = AdaptiveDouble(profile)
    original = provider.draft

    def draft(payload):  # first draft omits the evidence stance (model bio, 2026-11-26)
        value = original(payload)
        if not payload.get("gate_report"):
            for claim in value["claims"]:
                for link in claim["evidence"]:
                    link.pop("stance", None)
        return value
    provider.draft = draft
    report = AdaptiveRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "COMPLETED", report
    (repair,) = [json.loads(b["messages"][-1]["content"]) for b in provider.posts if "Repair ONLY" in b["messages"][0]["content"]]
    details = repair["gate_report"]["details"]
    assert repair["gate_report"]["code"] == "OUTPUT_SCHEMA_INVALID" and details["error_count"] >= 1
    assert any(e["loc"].endswith("stance") and e["type"] == "missing" for e in details["errors"])
