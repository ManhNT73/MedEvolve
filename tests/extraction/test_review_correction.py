"""A reviewer's correction is the decision for its unit: mechanical checks only, no model re-judges it.

Flow: the model checker cannot confirm a unit -> review task -> CORRECT_EXTRACTION -> unit PASSED -> run
committed without a model call -> verified result for Module 3 (docs/decision-log.md 2026-11-25).
"""

import copy

import pytest

from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.reporting import replay, verify_result
from medevolve.extraction.review import ReviewDecision, decide, task_view
from medevolve.extraction.runtime import BaselineRuntime

from .provider_double import ProviderDouble, prose_input


def _review_task(lab, monkeypatch, mode="unsupported"):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode=mode)
    assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "REVIEW_REQUIRED"
    (task_id,) = [r["task_id"] for r in pipeline.state.rows("SELECT task_id FROM extraction_review_tasks WHERE run_id=? AND status='OPEN'", (run["run_id"],))]
    return pipeline, repository, profile, run, provider, task_view(repository, task_id, profile)


def _correction(task, draft, reason="Đã đối chiếu nguồn"):
    return ReviewDecision(expected_revision=task["revision"], reviewed_artifact_hash=task["reviewed_artifact_hash"],
                          decision="CORRECT_EXTRACTION", reason=reason, draft=draft)


def test_correction_completes_the_run_without_any_model_call(lab, monkeypatch):
    pipeline, repository, profile, run, provider, task = _review_task(lab, monkeypatch)
    calls_before = len(provider.posts)
    # Counted at the decision, not against the task's timestamp: the run goes on with its other units after
    # the task is opened, so their CHECKs may be later than the task (unit order follows run-derived IDs).
    checks = "SELECT attempt_id FROM extraction_attempts WHERE run_id=? AND kind='CHECK'"
    checks_before = pipeline.state.rows(checks, (run["run_id"],))
    view = decide(repository, task["task_id"], _correction(task, task["draft"]), profile)
    assert view["status"] == "RESOLVED" and view["run_status"] == "COMPLETED" and view["warnings"] == []
    assert len(provider.posts) == calls_before  # the checker is not asked again
    assert pipeline.state.rows(checks, (run["run_id"],)) == checks_before
    result = verify_result(repository, run["run_id"], profile)
    assert result.claims and result.uncertainty_notes == []
    assert replay(repository, run["run_id"], profile)["verified"] is True
    output = pipeline.state.one("SELECT * FROM extraction_unit_outputs WHERE unit_id=?", (task["unit_id"],))
    report = repository.artifacts.load(output["gate_report_uri"])
    assert report["human_review"]["actor"] == "operator" and report["semantic_verdict"] is None
    assert output["draft_attempt_id"] == output["check_attempt_id"]


def test_a_draft_that_does_not_match_the_text_is_returned_at_once(lab, monkeypatch):
    pipeline, repository, profile, run, provider, task = _review_task(lab, monkeypatch)
    draft = copy.deepcopy(task["draft"])
    draft["mentions"][0]["source"]["quote"] = "không có trong văn bản"
    with pytest.raises(ExtractionError, match="REVIEW_DRAFT_INVALID") as error:
        decide(repository, task["task_id"], _correction(task, draft), profile)
    assert error.value.details["code"]
    # Nothing was written: the task stays open at the same revision, the run still waits.
    assert task_view(repository, task["task_id"], profile)["revision"] == task["revision"]
    assert repository.run(run["run_id"])["status"] == "REVIEW_REQUIRED"
    assert not pipeline.state.rows("SELECT * FROM extraction_attempts WHERE kind='REVIEW'")


def test_modality_rule_only_warns_on_a_correction_and_the_warning_is_published(lab, monkeypatch):
    pipeline, repository, profile, run, provider, task = _review_task(lab, monkeypatch)
    draft = copy.deepcopy(task["draft"])
    draft["claims"][0]["modality"] = "ASSERTED"  # the source says "có thể": the rule disagrees with the reviewer
    view = decide(repository, task["task_id"], _correction(task, draft, "Ngữ cảnh khẳng định chắc chắn"), profile)
    assert [w["code"] for w in view["warnings"]] == ["MODALITY_DROPPED"]
    assert view["run_status"] == "COMPLETED"
    result = verify_result(repository, run["run_id"], profile)
    assert result.claims[0].modality == "ASSERTED"
    assert result.uncertainty_notes == [f"REVIEWER_KEPT_DESPITE_RULE:MODALITY_DROPPED:{view['warnings'][0]['claim_id']}"]
    assert replay(repository, run["run_id"], profile)["verified"] is True


def test_without_the_run_profile_the_run_waits_and_commits_later_without_a_model(lab, monkeypatch):
    pipeline, repository, profile, run, provider, task = _review_task(lab, monkeypatch)
    view = decide(repository, task["task_id"], _correction(task, task["draft"]))
    assert view["run_status"] == "PLANNED"
    report = BaselineRuntime(repository, profile, None).run(run["run_id"])  # what resume / the cycle pipeline does
    assert report["status"] == "COMPLETED"


def test_retry_with_context_still_goes_through_the_model_checker(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="unsupported")
    assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "REVIEW_REQUIRED"
    task_id = pipeline.state.one("SELECT task_id FROM extraction_review_tasks WHERE run_id=?", (run["run_id"],))["task_id"]
    task = task_view(repository, task_id, profile)
    kind, blocks = next(((k, ids) for k, ids in task["context_options"].items() if ids), (None, None))
    if kind is None:
        pytest.skip("fixture unit has no context option")
    decide(repository, task_id, ReviewDecision(expected_revision=task["revision"], reviewed_artifact_hash=task["reviewed_artifact_hash"],
                                               decision="RETRY_WITH_CONTEXT", reason="Cần heading", context_kind=kind, block_ids=blocks), profile)
    provider.mode = "normal"
    before = len(provider.posts)
    assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "COMPLETED"
    kinds = [p["response_format"]["json_schema"]["name"] for p in provider.posts[before:]]
    assert "support_check" in kinds
