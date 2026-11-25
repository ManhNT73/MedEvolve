"""Modules 1/2 inside the cycle loop (medevolve/orchestration/pipeline.py).

Model calls go to the provider double; this checks the plumbing and the handoff rule (only complete,
verified Module 2 results reach modules 3–6), not extraction quality.
"""

import pytest

from medevolve.alignment import AlignmentPolicyConfig
from medevolve.evaluation import Variant, make_runner
from medevolve.extraction.runtime import BaselineRuntime
from medevolve.mesh import kg_mesh_records, load_mesh_json
from medevolve.orchestration import PrecomputedExtractor, ServiceAligner
from medevolve.orchestration.live import ModuleStore
from medevolve.orchestration.pipeline import CyclePipeline, time_cutoffs
from medevolve.validation import ValidationPolicyConfig

from .provider_double import ProviderDouble, prose_input

MESH = "tests/fixtures/alignment/mesh_snapshot.json"


def _runner():
    mesh = load_mesh_json(MESH)
    kg = {"revision": 1, "mesh_snapshot_id": mesh.snapshot_id, "mesh_records": kg_mesh_records(mesh),
          "local_concepts": [], "lexical_terms": [], "descriptions": [], "claims": []}
    return make_runner(kg, Variant.FULL, validation_config=ValidationPolicyConfig(), extractor=PrecomputedExtractor([]),
                       aligner=ServiceAligner(mesh, config=AlignmentPolicyConfig()))


def _store(pipeline, profile):
    # Only the B1 runs of the fixture: the inbox then maps M1's event onto the run prose_input planned.
    return ModuleStore(pipeline.state, pipeline.artifacts, pipeline.experiment, profile, variants={"EXT-B1-DIRECT"})


def test_unfinished_extraction_waits_and_enters_the_cycle_after_it_completes(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    store, runner = _store(pipeline, profile), _runner()
    cycles = CyclePipeline(store, runner, intake_variant="EXT-B1-DIRECT")

    first = cycles.run_cycle()
    assert first.entered == [] and first.report.batch == [] and first.report.new_proposals == 0
    (waiting,) = first.waiting
    assert (waiting.document_version_id, waiting.status, waiting.extraction_run_id) == (
        run["document_version_id"], "PLANNED", run["run_id"])

    # Module 2 finishes outside the loop (worker, or a reviewer closing the last unit).
    assert BaselineRuntime(repository, profile, ProviderDouble(profile).backend).run(run["run_id"])["status"] == "COMPLETED"
    second = cycles.run_cycle()
    assert second.waiting == []
    assert second.entered == [{"document_version_id": run["document_version_id"], "extraction_run_id": run["run_id"],
                               "due_cycle": 1, "delay_cycles": 1}]
    assert second.report.batch == [run["document_version_id"]] and second.report.new_proposals > 0
    assert cycles.run_cycle().entered == []  # handed over once


def test_review_required_run_is_never_handed_over_partially(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    store, runner = _store(pipeline, profile), _runner()
    provider = ProviderDouble(profile, mode="coverage")  # the checker flags missing content: unit not confirmed
    cycles = CyclePipeline(store, runner, extraction_backend=provider.backend, extraction_runs_per_cycle=1,
                           intake_variant="EXT-B1-DIRECT")
    report = cycles.run_cycle()
    assert [r["status"] for r in report.extraction] == ["REVIEW_REQUIRED"]
    (waiting,) = report.waiting
    assert waiting.status == "REVIEW_REQUIRED" and waiting.unresolved_units >= 1
    assert any(r.startswith("SEMANTIC_COVERAGE_UNRESOLVED") for r in waiting.reasons)
    assert report.entered == [] and runner.alignment_log == {} and report.report.new_proposals == 0


def test_live_cycle_runs_module2_then_replays_stored_responses(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    cycles = CyclePipeline(_store(pipeline, profile), _runner(), extraction_backend=provider.backend,
                           extraction_runs_per_cycle=1, intake_variant="EXT-B1-DIRECT")
    report = cycles.run_cycle()
    (done,) = report.extraction
    assert done["status"] == "COMPLETED" and done["calls"] == len(provider.posts) > 0
    assert [e["delay_cycles"] for e in report.entered] == [0] and report.report.steps

    # The same document extracted again by an independent run (no lineage): every answer is replayed.
    again = repository.enqueue_version(run["document_version_id"], profile, variant="EXT-B1-DIRECT", generation=1)
    replay = ProviderDouble(profile)
    executed = ModuleStore(pipeline.state, pipeline.artifacts, pipeline.experiment, profile).execute(replay.backend)
    assert [(r["extraction_run_id"], r["status"], r["calls"]) for r in executed] == [(again["run_id"], "COMPLETED", 0)]
    assert executed[0]["reused_calls"] == done["calls"] and replay.posts == []


def test_replay_store_refuses_module_work(lab, monkeypatch):
    pipeline, _, profile, _ = prose_input(lab, monkeypatch)
    store = _store(pipeline, profile)
    store.state.read_only = True  # what ModuleStore.open(writable=False) gives
    with pytest.raises(PermissionError):
        CyclePipeline(store, _runner(), extraction_runs_per_cycle=1)
    store.state.read_only = False


def test_partial_labelled_extraction_is_refused_by_the_cycle(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    assert BaselineRuntime(repository, profile, ProviderDouble(profile).backend).run(run["run_id"])["status"] == "COMPLETED"
    record, extraction = _store(pipeline, profile).view().ready[run["document_version_id"]]
    partial = extraction.model_copy(update={"uncertainty_notes": ["PARTIAL_DEMO: scope = 1 of 2 units"]})
    runner = _runner()
    runner.extractor.add(partial)
    report = runner.run_cycle([record])
    assert report.refused_extractions == {record.record_id: ["EXTRACTION_PARTIAL:PARTIAL_DEMO"]}
    assert report.new_proposals == 0 and runner.alignment_log == {}


def test_time_cutoffs_split_like_the_chronological_replay():
    keys = [("t1", "a"), ("t2", "b"), ("t3", "c")]
    assert time_cutoffs(keys, 2) == [("t2", "b"), ("t3", "c")]
    assert time_cutoffs(keys[:1], 3) == [("t1", "a"), ("t1", "a"), ("t1", "a")]
    assert time_cutoffs([], 2) == [("", ""), ("", "")]


def _other_profile(profile, revision):
    from dataclasses import replace
    backend = profile.config.backend.model_copy(update={"revision": revision})
    return replace(profile, config=profile.config.model_copy(update={"backend": backend}))


def test_runs_of_another_profile_do_not_take_the_cycle_slot(lab, monkeypatch):
    # The run prose_input planned (and a reprocess of it) belong to an earlier profile; they are older than
    # the run of the current profile, so with one slot per cycle they used to take it every cycle
    # (NOT_RUN:EXTRACTION_PROFILE_CHANGED) and the version never ran.
    pipeline, repository, old_profile, old_run = prose_input(lab, monkeypatch)
    old_reprocess = repository.enqueue_version(old_run["document_version_id"], old_profile, variant="EXT-B1-DIRECT",
                                               generation=1, parent_run_id=old_run["run_id"])
    profile = _other_profile(old_profile, "fixture-v2")
    current = repository.enqueue_version(old_run["document_version_id"], profile, variant="EXT-B1-DIRECT")
    provider = ProviderDouble(profile)
    cycles = CyclePipeline(_store(pipeline, profile), _runner(), extraction_backend=provider.backend,
                           extraction_runs_per_cycle=1, intake_variant="EXT-B1-DIRECT")
    report = cycles.run_cycle()
    assert {(r["extraction_run_id"], r["status"]) for r in report.extraction} == {
        (old_run["run_id"], "SKIPPED:EXTRACTION_PROFILE_CHANGED"),
        (old_reprocess["run_id"], "SKIPPED:EXTRACTION_PROFILE_CHANGED"),
        (current["run_id"], "COMPLETED")}  # generation 0 of the new profile is not blocked by generation 1 of the old
    assert report.summary()["m2_runs"] == 1 and report.summary()["m2_calls"] == len(provider.posts) > 0
    assert [e["extraction_run_id"] for e in report.entered] == [current["run_id"]]


def test_only_the_newest_generation_of_a_version_runs(lab, monkeypatch):
    pipeline, repository, profile, first = prose_input(lab, monkeypatch)
    second = repository.enqueue_version(first["document_version_id"], profile, variant="EXT-B1-DIRECT",
                                        generation=1, parent_run_id=first["run_id"])
    store = _store(pipeline, profile)
    assert [r["run_id"] for r in store.runnable()] == [second["run_id"]]
    executed = store.execute(ProviderDouble(profile).backend, max_runs=1)
    assert [(r["extraction_run_id"], r["status"]) for r in executed] == [
        (first["run_id"], "SKIPPED:SUPERSEDED_BY_GENERATION_1"), (second["run_id"], "COMPLETED")]
    assert repository.run(first["run_id"])["status"] == "PLANNED"  # skipped, never touched
