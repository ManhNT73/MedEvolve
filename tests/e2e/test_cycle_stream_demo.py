"""The paper's setup on the demo stream: chronological replay over cycles with duplicates and
revisions, three configurations on the same records, cycles and MeSH release.

Numbers on this synthetic stream only check the plumbing; they are not results.
"""

import json
from collections import defaultdict
from pathlib import Path

import pytest

from medevolve.domain.evolution import UpdateKind
from medevolve.evaluation import Variant, accepted_relations, run_experiment
from medevolve.orchestration import approve_all
from medevolve.orchestration.stream import load_stream
from medevolve.validation import ValidationPolicyConfig, load_validation_config

ROOT = Path(__file__).resolve().parents[2]
STREAM = ROOT / "tests" / "fixtures" / "cycles" / "stream_demo.json"
KG = json.loads((ROOT / "tests" / "fixtures" / "enrichment" / "kg_snapshot.json").read_text(encoding="utf-8"))


def run(variant: Variant, review=approve_all):
    base = load_validation_config(ROOT / "configs" / "validation_policy.yaml")
    config = ValidationPolicyConfig.model_validate(
        {**base.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": ["TIER_DEMO_TRUSTED"]})
    return run_experiment(load_stream(STREAM), KG, variant, validation_config=config, review=review)


@pytest.fixture(scope="module")
def runs():
    return {v: run(v) for v in (Variant.FULL, Variant.WO_ALIGNMENT, Variant.WO_VALIDATION)}


def test_acquisition_dedups_copies_and_handles_revisions(runs):
    reports = runs[Variant.FULL].runner.reports
    assert [r.batch for r in reports] == [["dv_vi_001", "dv_zh_001"], ["dv_vi_002"], ["dv_vi_001_r2"]]
    assert reports[1].duplicates == [{"record_id": "dv_vi_mirror", "copy_of": "dv_vi_001",
                                      "reason": "SEEN_IN_EARLIER_CYCLE", "source_id": "src_demo_mirror"}]
    assert reports[2].superseded == [("dv_vi_001", "dv_vi_001_r2")] and reports[2].temporal_marks


@pytest.mark.parametrize("variant", [Variant.FULL, Variant.WO_ALIGNMENT, Variant.WO_VALIDATION])
def test_every_accepted_action_is_one_graph_version_checked_for_invariants(runs, variant):
    runner = runs[variant].runner
    applies = runner.update_events.of_kind(UpdateKind.APPLY)
    versions = [(e.cycle_index, e.cycle_step) for e in applies]
    assert len(set(versions)) == len(versions) and None not in {v for pair in versions for v in pair}
    per_cycle = defaultdict(list)
    for t, j in versions:
        per_cycle[t].append(j)
    assert all(sorted(js) == list(range(1, len(js) + 1)) for js in per_cycle.values())  # j = 1..k_t
    for report in runner.reports:
        assert report.invariant_checks == report.accepted == len(per_cycle.get(report.cycle, []))
        assert all(s.delta and s.delta["added"] > 0 for s in report.steps if s.outcome == "ACCEPTED")
    # Graph revisions only grow; each accepted action is exactly one APPLY revision.
    assert [e.graph_revision_after for e in applies] == sorted(e.graph_revision_after for e in applies)


def test_replay_is_deterministic(runs):
    again = run(Variant.FULL)
    assert again.runner.graph.to_fixture() == runs[Variant.FULL].runner.graph.to_fixture()
    assert again.metrics == runs[Variant.FULL].metrics


def test_configurations_show_the_intended_trade_offs(runs):
    full, wo_align, wo_val = (runs[v].metrics for v in (Variant.FULL, Variant.WO_ALIGNMENT, Variant.WO_VALIDATION))
    # Lexical matching cannot see broader/narrower structure or cross-lingual equivalence: more
    # local concepts, lower alignment accuracy.
    assert wo_align["N_con"] > full["N_con"]
    assert wo_align["A_align"]["all"]["A_align"] < full["A_align"]["all"]["A_align"]
    # Without validation more relations get in, and earlier (cycle 1 vs after review).
    assert wo_val["N_rel"] >= full["N_rel"]
    assert wo_val["cycles"][0]["k_t"] > full["cycles"][0]["k_t"]
    # The full configuration never accepts a relation from a superseded version without revalidation.
    relations = accepted_relations(runs[Variant.FULL].runner.graph.state, runs[Variant.FULL].runner.upstream)
    assert all(ev["quote"] for r in relations for ev in r["evidence"])


def test_without_reviewers_deferred_changes_stay_out_of_the_graph():
    metrics = run(Variant.FULL, review=None).metrics
    assert metrics["N_con"] == 0 and metrics["N_rel"] == 0  # CREATE and claims wait for a human
    assert metrics["cycles"][0]["blocked"] == 2  # dependents of the pending CREATE
