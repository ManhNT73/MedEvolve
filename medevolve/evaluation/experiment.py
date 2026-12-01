"""One configuration replayed over a record stream (paper §2 setup), returning the paper metrics."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.enums import ReviewTaskKind, ReviewTaskStatus
from medevolve.enrichment import EnrichmentPolicyConfig
from medevolve.evaluation.metrics import GoldMention, alignment_accuracy, graph_counts
from medevolve.evaluation.review_file import FileReviewer, ReviewFile, ReviewPoint
from medevolve.evaluation.variants import Variant, lexical_aligner, validation_config_for
from medevolve.evolution.config import EvolutionPolicyConfig
from medevolve.mesh import MeshSnapshot, mesh_snapshot_from_data
from medevolve.orchestration.clock import LogicalClock
from medevolve.orchestration.cycle import Aligner, CycleRunner, PrecomputedAligner, PrecomputedExtractor, ReviewPolicy
from medevolve.orchestration.stream import RecordStream
from medevolve.persistence.graph_memory import InMemoryGraphStore
from medevolve.persistence.memory import InMemoryUpstreamStore
from medevolve.validation import SemanticJudge, ValidationPolicyConfig, build_judge
from medevolve.validation.transitions import Clock


@dataclass
class ExperimentRun:
    variant: Variant
    runner: CycleRunner
    metrics: dict[str, Any]
    # With a review file: the cycle after which the run stopped for undecided review tasks (None = all cycles ran).
    awaiting_review_after_cycle: int | None = None
    review_points: list[ReviewPoint] = field(default_factory=list)


def make_runner(
    kg_fixture: dict[str, Any],
    variant: Variant,
    *,
    validation_config: ValidationPolicyConfig,
    sources: list[Any] = (),
    extractor: Any,
    aligner: Aligner | None = None,
    alignments: dict[str, list] | None = None,
    enrichment_config: EnrichmentPolicyConfig | None = None,
    evolution_config: EvolutionPolicyConfig | None = None,
    mesh: MeshSnapshot | None = None,
    judge: SemanticJudge | None = None,
    clock: Clock | None = None,
    enrichment_chat_client: Any = None,
    enrichment_cache: Any = None,
    judge_workers: int = 1,
) -> CycleRunner:
    """The cycle runner of one variant: G_0 from `kg_fixture`; only the named component changes.

    `aligner` replaces precomputed `alignments` in FULL/WO_VALIDATION (e.g. a `ServiceAligner` running
    Module 3 live on G_{t-1}); WO_ALIGNMENT always uses lexical matching.
    """
    validation = validation_config_for(variant, validation_config)
    upstream = InMemoryUpstreamStore()
    for source in sources:
        upstream.add_source(source)
    if variant is Variant.WO_ALIGNMENT:
        aligner = lexical_aligner(mesh or mesh_snapshot_from_data(kg_fixture, source_name="kg-fixture"))
    elif aligner is None:
        aligner = PrecomputedAligner(alignments or {})
    return CycleRunner(
        graph=InMemoryGraphStore.from_kg_fixture(copy.deepcopy(kg_fixture)), upstream=upstream,
        extractor=extractor, aligner=aligner,
        enrichment_config=enrichment_config, validation_config=validation, evolution_config=evolution_config,
        judge=judge or build_judge(validation.judge),
        enrichment_chat_client=enrichment_chat_client, enrichment_cache=enrichment_cache, judge_workers=judge_workers,
        **({"clock": clock} if clock is not None else {}),
    )


def experiment_metrics(runner: CycleRunner, variant: Variant, gold_alignment: list[dict[str, Any]] = ()) -> dict[str, Any]:
    gold = [GoldMention.model_validate(g) for g in gold_alignment]
    return {
        "variant": variant.value,
        **graph_counts(runner.graph.state),
        "A_align": alignment_accuracy(gold, runner.alignment_log) if gold else None,
        "review_tasks": review_counts(runner),
        "cycles": [r.summary() for r in runner.reports],
    }


def review_counts(runner: CycleRunner) -> dict[str, int]:
    """Pre-apply review tasks raised (the reviewers' cost) and how they ended."""
    tasks = [t for t in runner.reviews.all() if t.kind is ReviewTaskKind.PRE_APPLY]
    decided = [t for t in tasks if t.status is ReviewTaskStatus.DECIDED]
    return {
        "raised": len(tasks),
        "approved": sum(t.decision.value == "APPROVE" for t in decided),
        "rejected": sum(t.decision.value == "REJECT" for t in decided),
        "open": sum(t.status is ReviewTaskStatus.OPEN for t in tasks),
        "superseded": sum(t.status is ReviewTaskStatus.SUPERSEDED for t in tasks),
    }


def run_experiment(
    stream: RecordStream,
    kg_fixture: dict[str, Any],
    variant: Variant,
    *,
    validation_config: ValidationPolicyConfig,
    enrichment_config: EnrichmentPolicyConfig | None = None,
    evolution_config: EvolutionPolicyConfig | None = None,
    review: ReviewPolicy | None = None,
    reviewer_id: str = "reviewer",
    n_cycles: int | None = None,
    mesh: MeshSnapshot | None = None,
    judge: SemanticJudge | None = None,
    aligner: Aligner | None = None,
    on_cycle: Any = None,
    review_file: ReviewFile | None = None,
    clock: Clock | None = None,
    runner_hook: Any = None,
    enrichment_chat_client: Any = None,
    enrichment_cache: Any = None,
    final_review_cycle: bool = False,
) -> ExperimentRun:
    """Same records, cycles and MeSH release for every variant; only the named component changes.

    `review` stands for the reviewers acting between cycles (None: deferred proposals stay pending).
    `aligner` replaces the stream's precomputed alignments in the FULL/WO_VALIDATION variants (e.g. a
    `ServiceAligner` running Module 3 live on G_{t-1}); WO_ALIGNMENT always uses lexical matching.
    `review_file` = human reviewers through a JSON decision file (`review_file.py`): decisions apply
    between cycles, the run stops after the first cycle with undecided tasks (`awaiting_review_after_cycle`).
    `clock` defaults to a `LogicalClock` pinned to the stream, so a replay reproduces every record.
    `enrichment_chat_client` / `enrichment_cache`: the Module 4 agent's model and answer cache (used when
    `enrichment_config.agent` is set); a file cache makes review-file replays free and identical.
    `final_review_cycle` appends one cycle without records, so the tasks raised by the last cycle that has
    records are reviewed too and the approved proposals are applied (like `run_live.py --review approve-all`).
    """
    if review is not None and review_file is not None:
        raise ValueError("pass either a review policy or a review file, not both")
    clock = clock or LogicalClock()
    runner = make_runner(
        kg_fixture, variant, validation_config=validation_config, sources=stream.sources,
        extractor=PrecomputedExtractor(stream.extractions), aligner=aligner, alignments=stream.alignments,
        enrichment_config=enrichment_config, evolution_config=evolution_config, mesh=mesh, judge=judge, clock=clock,
        enrichment_chat_client=enrichment_chat_client, enrichment_cache=enrichment_cache,
    )
    if runner_hook is not None:
        runner_hook(runner)  # e.g. a CLI that prints per-cycle alignment counts
    file_reviewer = FileReviewer(review_file) if review_file is not None else None
    cycles, awaiting = stream.cycles(n_cycles) + ([[]] if final_review_cycle else []), None
    for t, records in enumerate(cycles, start=1):
        if isinstance(clock, LogicalClock):
            clock.advance_to(max((r.acquired_at for r in records), default=None))
        report = runner.run_cycle(records)
        if file_reviewer is not None:
            # Reviewers act between cycles only: tasks raised in the last cycle stay pending (not accepted).
            point = file_reviewer.after_cycle(runner, report.cycle, review=t < len(cycles))
            decided = point.decided
        else:
            decided = runner.review(review, reviewer_id=reviewer_id) if review is not None else []
        if on_cycle is not None:
            on_cycle(report, decided)
        if file_reviewer is not None and point.pending:
            awaiting = report.cycle
            break
    return ExperimentRun(variant, runner, experiment_metrics(runner, variant, stream.gold_alignment),
                         awaiting_review_after_cycle=awaiting,
                         review_points=file_reviewer.points if file_reviewer is not None else [])
