import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from medevolve.extraction.budget import BudgetLedger, PILOT_ID, request_reservation
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.execution import ExecutionStore
from medevolve.extraction.models import ExtractionResult
from medevolve.extraction.reporting import export_result, replay, verify_result
from medevolve.extraction.runtime import BaselineRuntime
from medevolve.extraction import cli
from medevolve.ingestion.models import digest
from .provider_double import ProviderDouble, prose_input
from .support import prepared
import tests.support.environment as environment


@pytest.mark.parametrize("misplaced_field", ["predicate", "modality"])
def test_evidence_role_must_support_its_declared_field(lab,monkeypatch,misplaced_field):
    pipeline,repository,profile,run = prose_input(lab,monkeypatch)
    provider = ProviderDouble(profile)
    original = provider.draft
    def draft(payload):
        value = original(payload)
        for claim in value['claims']:
            for link in claim['evidence']:
                if link['field_path'] == misplaced_field:
                    link['field_path'] = 'subject_mention_id'
        return value
    provider.draft = draft
    report = BaselineRuntime(repository,profile,provider.backend).run(run['run_id'])
    assert report['status'] == 'REVIEW_REQUIRED'
    assert report['checkpoint']['stop_reason'] == 'ASSERTION_EVIDENCE_MISSING'
    assert not pipeline.state.rows('SELECT * FROM extraction_results')


@pytest.mark.parametrize("language", ["vi", "zh"])
def test_baseline_commits_once_and_replay_export_never_call_provider(lab, monkeypatch, tmp_path, language):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch, language)
    provider = ProviderDouble(profile)
    runtime = BaselineRuntime(repository, profile, provider.backend)
    result = runtime.run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    expected_calls = 2 * len(repository.units(run["run_id"]))
    assert len(provider.posts) == expected_calls
    assert result["budget"]["calls"] == expected_calls
    assert result["budget"]["reserved_usd"] == 0
    assert result["budget"]["spent_usd"] > 0
    output = verify_result(repository, run["run_id"], profile)
    assert len(output.claims) == 1 and output.claims[0].modality == "POSSIBLE"
    assert output.validation_status == "NOT_EVALUATED"
    assert len(output.claims[0].qualifiers) == (1 if language == "vi" else 0)
    request_count = len(provider.requests)
    assert runtime.run(run["run_id"])["result"] == result["result"]
    assert replay(repository, run["run_id"], profile)["model_called"] is False
    export_result(repository, run["run_id"], profile, tmp_path / "export")
    assert len(provider.requests) == request_count
    assert json.loads((tmp_path / "export/result.json").read_text(encoding="utf-8")) == output.model_dump()
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM outbox_events WHERE event_type='extraction.completed'")["n"] == 1
    assert pipeline.state.db.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_EXTRACTION_RECORD"):
        pipeline.state.db.execute("UPDATE mentions SET payload='{}' WHERE run_id=?", (run["run_id"],))
    for call in pipeline.state.rows("SELECT request_uri,response_uri FROM extraction_attempts"):
        for uri in call.values():
            raw = pipeline.artifacts.read(uri)
            assert b"sk-or-v1-fixture-secret" not in raw
            assert b"hidden reasoning" not in raw


@pytest.mark.parametrize("point", ["response_persisted", "unit_staged", "result_artifact_written", "before_commit_end"])
def test_crash_recovery_reuses_responses_and_preserves_atomic_commit(lab, monkeypatch, point):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    triggered = False
    def crash(current):
        nonlocal triggered
        if current == point and not triggered:
            triggered = True
            raise RuntimeError("injected crash")
    with pytest.raises(RuntimeError, match="injected crash"):
        BaselineRuntime(repository, profile, provider.backend, fault=crash).run(run["run_id"])
    assert not pipeline.state.rows("SELECT * FROM extraction_results")
    assert not pipeline.state.rows("SELECT * FROM outbox_events WHERE event_type='extraction.completed'")
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    assert len(provider.posts) == 2 * len(repository.units(run["run_id"]))
    assert len(pipeline.state.rows("SELECT * FROM extraction_results")) == 1


@pytest.mark.parametrize("mode,code", [("refusal", "MODEL_REFUSAL"), ("truncated", "OUTPUT_TRUNCATED"), ("invalid", "OUTPUT_SCHEMA_INVALID"), ("unsupported", "UNSUPPORTED_EXTRACTION"), ("coverage", "SEMANTIC_COVERAGE_UNRESOLVED")])
def test_invalid_or_unsupported_output_never_completes(lab, monkeypatch, mode, code):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode=mode)
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED"
    assert pipeline.state.rows("SELECT * FROM extraction_review_tasks WHERE reason=?", (code,))
    assert not pipeline.state.rows("SELECT * FROM extraction_results")
    assert not pipeline.state.rows("SELECT * FROM outbox_events WHERE event_type='extraction.completed'")
    assert result["budget"]["calls"] > 0


def test_timeout_retains_reservation_and_is_not_automatically_retried(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="timeout")
    runtime = BaselineRuntime(repository, profile, provider.backend)
    result = runtime.run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED"
    assert len(provider.posts) == 1
    assert result["budget"]["reserved_usd"] > 0
    assert result["budget"]["unknown_usage_calls"] == 1
    with pytest.raises(ExtractionError, match="RUN_NOT_EXECUTABLE"):
        runtime.run(run["run_id"])
    assert len(provider.posts) == 1


def test_missing_usage_keeps_reservations_after_success(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="missing_usage")
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    assert result["budget"]["spent_usd"] == 0
    assert result["budget"]["reserved_usd"] > 0
    assert result["budget"]["unknown_usage_calls"] == len(provider.posts)


def test_known_503_retries_with_same_request_and_bounded_usage(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="error_once")
    waits = []
    result = BaselineRuntime(repository, profile, provider.backend, sleep=waits.append).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    assert len(provider.posts) == 2 * len(repository.units(run["run_id"])) + 1
    assert provider.posts[0] == provider.posts[1]
    assert waits == [0]


def test_transport_attempt_limit_is_terminal(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="always_503")
    result = BaselineRuntime(repository, profile, provider.backend, sleep=lambda _: None).run(run["run_id"])
    assert result["status"] == "FAILED"
    assert len(provider.posts) == 3


def test_global_pilot_budget_cannot_be_reset_by_new_generation(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    body = {"messages": [{"content": "x" * 20000}], "max_tokens":profile.config.backend.max_output_tokens}
    _,reservation = request_reservation(body,profile.config.backend)
    cap = reservation*1.5
    limits = profile.config.limits.model_copy(update={"pilot_cost_cap_usd":cap,"max_cost_usd_per_run":cap})
    profile = replace(profile, config=profile.config.model_copy(update={"limits": limits}))
    first = repository.enqueue_version(run["document_version_id"], profile, variant="EXT-B1-DIRECT")
    second = repository.enqueue_version(run["document_version_id"], profile, variant="EXT-B1-DIRECT", generation=1, parent_run_id=first["run_id"])
    execution = ExecutionStore(repository)
    budget = BudgetLedger(execution, profile)
    left, right = execution.acquire(first["run_id"]), execution.acquire(second["run_id"])
    unit_left = repository.units(first["run_id"])[0]["unit_id"]
    unit_right = repository.units(second["run_id"])[0]["unit_id"]
    # A realistic schema-sized request holds enough reservations to hit the cap.
    call = budget.reserve(left, unit_left, "EXTRACT", "first", body)
    with pytest.raises(ExtractionError, match="BUDGET_EXHAUSTED"):
        budget.reserve(right, unit_right, "CHECK", "second", body)
    pilot = repository.state.one("SELECT * FROM extraction_pilot_budgets WHERE pilot_id=?", (profile.config.limits.pilot_id,))
    assert pilot["reserved_usd"] == call["reserved_cost"] > 0
    assert budget.snapshot(second["run_id"])["calls"] == 0
    execution.release(left)
    execution.release(right)


def test_stale_worker_cannot_publish_but_saved_units_can_resume(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    def steal(point):
        if point == "result_artifact_written":
            pipeline.state.db.execute("UPDATE extraction_runs SET fencing_token=fencing_token+1,lease_owner='replacement',lease_until=? WHERE run_id=?", ((datetime.fromisoformat(repository.clock()) + timedelta(seconds=180)).isoformat(), run["run_id"]))
    with pytest.raises(ExtractionError, match="WORKER_LEASE_STALE"):
        BaselineRuntime(repository, profile, provider.backend, fault=steal).run(run["run_id"])
    assert not pipeline.state.rows("SELECT * FROM extraction_results")
    count = len(provider.posts)
    pipeline.state.db.execute("UPDATE extraction_runs SET lease_until='2000-01-01T00:00:00+00:00' WHERE run_id=?", (run["run_id"],))
    assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "COMPLETED"
    assert len(provider.posts) == count


def test_empty_valid_is_distinct_from_refusal(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="empty")
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    exported = verify_result(repository, run["run_id"], profile)
    assert exported.mentions == [] and exported.claims == []
    assert exported.coverage.empty_valid_units == exported.coverage.required_units


def test_missing_key_prevents_any_reservation_or_post(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    provider.backend.api_key = None
    with pytest.raises(ExtractionError, match="OPENROUTER_API_KEY_REQUIRED"):
        BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert not pipeline.state.rows("SELECT * FROM extraction_attempts")
    assert provider.posts == []


def test_changed_inventory_is_blocked_before_paid_call(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    row = repository.units(run["run_id"])[0]
    altered = json.loads(row["payload"])
    altered["text"] += "unmapped text"
    pipeline.state.db.execute("UPDATE extraction_units SET payload=? WHERE unit_id=?", (json.dumps(altered), row["unit_id"]))
    provider = ProviderDouble(profile)
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["checkpoint"]["stop_reason"] == "UNIT_INVENTORY_CHANGED"
    assert provider.posts == []


def test_prose_baseline_defers_table_to_context_review(lab):
    pipeline, event, profile, _, repository = prepared(lab)
    run = repository.enqueue_version(event["document_version_id"], profile, variant="EXT-B1-DIRECT")
    provider = ProviderDouble(profile)
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED"
    assert pipeline.state.rows("SELECT * FROM extraction_review_tasks WHERE reason='TABLE_CONTEXT_INCOMPLETE'")
    assert not pipeline.state.rows("SELECT * FROM extraction_results")
    assert all(not any(s["block_type"] == "table" for s in json.loads(body["messages"][-1]["content"])["segments"]) for body in provider.posts)


def test_budget_denial_happens_before_post(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    limits = profile.config.limits.model_copy(update={"pilot_cost_cap_usd": 0.00000001, "max_cost_usd_per_run": 0.00000001})
    profile = replace(profile, config=profile.config.model_copy(update={"limits": limits}))
    run = repository.enqueue_version(run["document_version_id"], profile, variant="EXT-B1-DIRECT")
    provider = ProviderDouble(profile)
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED" and result["budget"]["calls"] == 0
    assert result["checkpoint"]["stop_reason"] == "BUDGET_EXHAUSTED"
    assert provider.posts == []


def test_reported_usage_above_reservation_stops_further_calls(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="expensive")
    result = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["checkpoint"]["stop_reason"] == "PROVIDER_USAGE_EXCEEDS_RESERVATION"
    assert result["budget"]["spent_usd"] == 0.02
    assert len(provider.posts) == 1


def test_historical_verification_does_not_require_provider_permission(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "COMPLETED"
    source = pipeline.source(pipeline.state.one("SELECT source_id FROM documents")["source_id"])
    source.policy.allow_provider, source.policy.enabled = False, False
    pipeline.register(source)
    calls = len(provider.posts)
    assert verify_result(repository, run["run_id"], profile).schema_version == "2.0"
    assert len(provider.posts) == calls


def test_replay_uses_committed_profile_snapshot_after_profile_changes(lab,monkeypatch):
    _,repository,profile,run = prose_input(lab,monkeypatch)
    provider = ProviderDouble(profile)
    assert BaselineRuntime(repository,profile,provider.backend).run(run['run_id'])['status'] == 'COMPLETED'
    changed = replace(profile,config=profile.config.model_copy(update={'backend':profile.config.backend.model_copy(update={'revision':'future-not-used'})}))
    assert verify_result(repository,run['run_id'],changed).model_metadata.model_revision == profile.config.backend.revision
    assert replay(repository,run['run_id'],changed)['reduce_replayed']


def test_cli_baseline_run_and_read_only_replay(lab, monkeypatch, tmp_path, capsys):
    pipeline, _, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    config = tmp_path / "experiment.yaml"
    config.write_text(yaml.safe_dump(pipeline.experiment.model_dump()), encoding="utf-8")
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(profile.config.model_dump()), encoding="utf-8")
    for name in (profile.config.entity_registry, profile.config.relation_registry, profile.config.qualifier_registry):
        (tmp_path / name).write_text((Path("configs/extraction") / name).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(cli, "OpenRouterBackend", lambda _: provider.backend)
    args = ["--config", str(config), "--profile", str(profile_path)]
    assert cli.main(args + ["run", "--document-version", run["document_version_id"]]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "COMPLETED"
    calls = len(provider.requests)
    assert cli.main(args + ["replay", report["run_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["model_called"] is False
    assert len(provider.requests) == calls
    assert cli.main(args + ["reprocess", report["run_id"], "--reason", "independent fixture replicate"]) == 0
    replicated = json.loads(capsys.readouterr().out)
    assert replicated["run_id"] != report["run_id"] and replicated["status"] == "COMPLETED"
    assert replicated["pilot_budget"]["spent_usd"] > report["pilot_budget"]["spent_usd"]


def test_negative_claim_description_and_abbreviation_survive_commit(lab, monkeypatch):
    monkeypatch.setattr(environment, "ZH_PARAGRAPH", "疾病甲可简称为病甲。在儿童中，药物乙不用于治疗疾病甲。此段仅为合成说明，不是医学建议。")
    pipeline, repository, profile, run = prose_input(lab, monkeypatch, "zh")
    provider = ProviderDouble(profile)
    original = provider.draft
    def rich(payload):
        segment = next((s for s in payload["segments"] if "药物乙" in s["text"]), None)
        if segment is None:
            return original(payload)
        source = {"block_id": segment["block_id"], "left_context": None, "right_context": None}
        def hint(quote, left=None):
            return {**source, "quote": quote, "left_context": left}
        return {"schema_version": "1.0", "mentions": [
            {"mention_id": "long", "source": hint("疾病甲", ""), "entity_type": "DISEASE_OR_SYNDROME", "language": "zh"},
            {"mention_id": "short", "source": hint("病甲", "可简称为"), "entity_type": "DISEASE_OR_SYNDROME", "language": "zh"},
            {"mention_id": "drug", "source": hint("药物乙"), "entity_type": "DRUG_OR_CHEMICAL", "language": "zh"},
            {"mention_id": "target", "source": hint("疾病甲", "治疗"), "entity_type": "DISEASE_OR_SYNDROME", "language": "zh"}
        ], "mention_links": [{"link_id": "abbrev", "from_mention_id": "short", "to_mention_id": "long", "link_type": "ABBREVIATION_OF", "evidence": [hint("疾病甲可简称为病甲。")]}], "descriptions": [{"description_id": "description", "subject_mention_id": "long", "source": hint("疾病甲可简称为病甲。"), "description_type": "CHARACTERIZATION"}], "claims": [{"claim_id": "negative", "subject_mention_id": "drug", "object_mention_id": "target", "predicate": "TREATMENT_CONTEXT", "polarity": "NEGATIVE", "modality": "ASSERTED", "statement_kind": "DESCRIPTIVE", "relation_surface": "不用于治疗", "evidence": [{"source": hint("在儿童中，药物乙不用于治疗疾病甲。"), "field_path": "predicate", "role": "RELATION_CUE", "stance": "SUPPORTS"}, {"source": hint("不用于治疗"), "field_path": "polarity", "role": "NEGATION_CUE", "stance": "SUPPORTS"}], "qualifiers": [{"type": "POPULATION", "source": hint("儿童"), "applies_to": "CLAIM"}], "attribution": "DOCUMENT_AUTHOR", "author_stance": "ASSERTS", "citation_refs": [], "uncertainty_notes": []}], "uncertainty_notes": [], "empty_reason": None}
    # Anchor the first repeated occurrence with right context, not an empty prefix.
    def resolved(payload):
        draft = rich(payload)
        if draft["mentions"] and draft["mentions"][0]["mention_id"] == "long":
            draft["mentions"][0]["source"]["right_context"] = "可简称为"
        return draft
    provider.draft = resolved
    report = BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert report["status"] == "COMPLETED", report
    result = verify_result(repository, run["run_id"], profile)
    assert result.claims[0].polarity == "NEGATIVE"
    assert result.claims[0].predicate == "TREATMENT_CONTEXT"
    assert result.claims[0].qualifiers[0].surface == "儿童"
    assert result.descriptions[0].text == "疾病甲可简称为病甲。"
    assert result.mention_links[0].link_type == "ABBREVIATION_OF"
    assert len(pipeline.state.rows("SELECT * FROM mentions WHERE run_id=?", (run["run_id"],))) == 4


@pytest.mark.parametrize("changed,code", [("revision", "MODEL_REVISION_CHANGED"), ("price", "INPUT_PRICE_CEILING_TOO_LOW")])
def test_preflight_does_not_silently_accept_changed_model_or_price(lab, monkeypatch, changed, code):
    _, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    def modified(request):
        response = provider.handle(request)
        if request.url.path.endswith("/endpoints"):
            payload = response.json()
            endpoint = payload["data"]["endpoints"][0]
            if changed == "revision":
                endpoint["name"] = "unapproved-revision"
            else:
                endpoint["pricing"]["prompt"] = "1"
            return httpx.Response(200, json=payload)
        return response
    provider.backend.client = httpx.Client(base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(modified))
    with pytest.raises(ExtractionError, match=code):
        BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])
    assert provider.posts == []
