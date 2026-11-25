"""Module 3 on G_{t-1} inside the experiment's review loop: decisions recorded per graph content, replayed
exactly (no model call) when a cycle is replayed, never reused for another graph."""

import json
from pathlib import Path

from builders import agent_config

from medevolve.alignment.service import build_adjudicator
from medevolve.domain.enums import AlignmentStatus
from medevolve.evaluation import ReviewFile, Variant, experiment_identity, run_experiment
from medevolve.llm import InMemoryResponseCache
from medevolve.mesh import load_mesh_json
from medevolve.orchestration import ServiceAligner
from medevolve.orchestration.stream import load_stream
from medevolve.persistence.alignment_records import AlignmentRecordStore, graph_content_digest
from medevolve.persistence.graph_memory import InMemoryGraphStore
from medevolve.validation import load_validation_config

ROOT = Path(__file__).resolve().parents[3]
STREAM = ROOT / "tests" / "fixtures" / "cycles" / "stream_demo.json"
KG_PATH = ROOT / "tests" / "fixtures" / "alignment" / "kg_snapshot.json"
KG = json.loads(KG_PATH.read_text(encoding="utf-8"))
MESH = load_mesh_json(ROOT / "tests" / "fixtures" / "alignment" / "mesh_snapshot.json")
CONFIG = load_validation_config(ROOT / "configs" / "validation_policy.yaml")


class Down:
    """A provider that always fails (counts calls)."""

    def __init__(self, error=ConnectionError):
        self.error, self.calls = error, 0

    def complete(self, **_):
        self.calls += 1
        raise self.error("provider down")


class NoCalls:
    def complete(self, **_):
        raise AssertionError("a recorded cycle must not call the model")


def run(tmp_path, *, adjudicator=None, config=None, retry_degraded=False, decide=None):
    records = AlignmentRecordStore(tmp_path / "full.alignments.jsonl", retry_degraded=retry_degraded)
    aligner = ServiceAligner(MESH, config=config, adjudicator=adjudicator, records=records)
    identity = experiment_identity(variant="full", stream_path=STREAM, kg_path=KG_PATH, n_cycles=None,
                                   validation_config=CONFIG, mesh_digest=MESH.manifest.source_digest,
                                   alignment={"mode": "live"})
    review_file = ReviewFile.open(tmp_path / "full.json", identity)
    try:
        result = run_experiment(load_stream(STREAM), KG, Variant.FULL, validation_config=CONFIG, aligner=aligner,
                                review_file=review_file)
    finally:
        review_file.save()
    if decide:
        data = json.loads((tmp_path / "full.json").read_text(encoding="utf-8"))
        for e in data["tasks"]:
            if e["decision"] is None:
                e.update(decision=decide, reviewer="annotator_1", reason="checked")
        (tmp_path / "full.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return result, aligner, records


def agent(chat):
    config = agent_config(on_failure="DEGRADE")
    return config, build_adjudicator(config, chat_client=chat, cache=InMemoryResponseCache())


def test_recorded_cycles_replay_their_alignments_without_recomputing(tmp_path):
    first, aligner, _ = run(tmp_path, decide="APPROVE")
    assert aligner.stats == {"replayed": 0, "computed": 6}
    second, aligner, records = run(tmp_path, decide="APPROVE")
    # Cycle 1 replayed from the records; cycle 2 (new) decided on G_1.
    assert aligner.stats == {"replayed": 6, "computed": 2} and records.loaded == 6
    third, aligner, _ = run(tmp_path)
    assert aligner.stats == {"replayed": 8, "computed": 1} and third.awaiting_review_after_cycle is None
    fourth, aligner, _ = run(tmp_path)
    assert aligner.stats == {"replayed": 9, "computed": 0}
    assert fourth.runner.graph.to_fixture() == third.runner.graph.to_fixture()
    assert {k: v for k, v in fourth.runner.alignment_log.items()} == third.runner.alignment_log
    assert [p.replay for p in fourth.review_points] == ["VERIFIED", "VERIFIED", "VERIFIED"]


def test_live_alignment_reads_the_graph_reviewers_changed(tmp_path):
    # Cycle 2 aligns on G_1 = G_0 (approvals of cycle 1 are applied inside cycle 2); cycle 3 on G_2,
    # which holds the approved local concept / aliases: different namespace, decided again.
    run(tmp_path, decide="APPROVE")
    run(tmp_path, decide="APPROVE")
    result, _, records = run(tmp_path)
    reports = result.runner.reports
    assert [r.revision_before for r in reports] == [45, 45, 50]
    namespaces = {ns for ns, _ in records._records}
    assert len(namespaces) == 2  # G_0 (cycles 1 and 2) and G_2 (cycle 3)


def test_degraded_decisions_are_replayed_too_until_retried(tmp_path):
    down = Down()
    config, adjudicator = agent(down)
    first, aligner, records = run(tmp_path, adjudicator=adjudicator, config=config)
    assert down.calls > 0 and records.degraded() == aligner.stats["computed"] == 6
    statuses = {a.alignment_status for a in first.runner.alignment_log.values()}
    assert statuses == {AlignmentStatus.DEGRADED}
    # Replay: the recorded DEGRADED decisions come back, the model is not asked again.
    config, adjudicator = agent(NoCalls())
    again, aligner, _ = run(tmp_path, adjudicator=adjudicator, config=config)
    assert aligner.stats == {"replayed": 6, "computed": 0}
    assert again.runner.alignment_log == first.runner.alignment_log
    # --retry-degraded: decided again (here the provider is still down; nobody has decided anything yet,
    # so the recomputed cycle is accepted).
    still_down = Down(TimeoutError)
    config, adjudicator = agent(still_down)
    retried, aligner, _ = run(tmp_path, adjudicator=adjudicator, config=config, retry_degraded=True)
    assert still_down.calls > 0 and aligner.stats["computed"] == 6
    assert retried.review_points[0].replay == "RECOMPUTED"


def test_same_revision_number_with_another_local_layer_is_another_namespace():
    base = InMemoryGraphStore.from_kg_fixture(json.loads(json.dumps(KG)))
    other_fixture = json.loads(json.dumps(KG))
    other_fixture["lexical_terms"] = other_fixture["lexical_terms"][:-1]
    other = InMemoryGraphStore.from_kg_fixture(other_fixture)
    assert base.revision == other.revision
    assert graph_content_digest(base.snapshot()) != graph_content_digest(other.snapshot())
    assert graph_content_digest(base.snapshot()) == graph_content_digest(
        InMemoryGraphStore.from_kg_fixture(json.loads(json.dumps(KG))).snapshot())
