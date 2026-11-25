"""One configuration replayed over a record stream (paper §2 setup), returning the paper metrics."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from medevolve.enrichment import EnrichmentPolicyConfig
from medevolve.evaluation.metrics import GoldMention, alignment_accuracy, graph_counts
from medevolve.evaluation.variants import Variant, lexical_aligner, validation_config_for
from medevolve.evolution.config import EvolutionPolicyConfig
from medevolve.mesh import MeshSnapshot, mesh_snapshot_from_data
from medevolve.orchestration.cycle import Aligner, CycleRunner, PrecomputedAligner, PrecomputedExtractor, ReviewPolicy
from medevolve.orchestration.stream import RecordStream
from medevolve.persistence.graph_memory import InMemoryGraphStore
from medevolve.persistence.memory import InMemoryUpstreamStore
from medevolve.validation import SemanticJudge, ValidationPolicyConfig, build_judge


@dataclass
class ExperimentRun:
    variant: Variant
    runner: CycleRunner
    metrics: dict[str, Any]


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
    )


def experiment_metrics(runner: CycleRunner, variant: Variant, gold_alignment: list[dict[str, Any]] = ()) -> dict[str, Any]:
    gold = [GoldMention.model_validate(g) for g in gold_alignment]
    return {
        "variant": variant.value,
        **graph_counts(runner.graph.state),
        "A_align": alignment_accuracy(gold, runner.alignment_log) if gold else None,
        "cycles": [r.summary() for r in runner.reports],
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
) -> ExperimentRun:
    """Same records, cycles and MeSH release for every variant; only the named component changes.

    `review` stands for the reviewers acting between cycles (None: deferred proposals stay pending).
    `aligner` replaces the stream's precomputed alignments in the FULL/WO_VALIDATION variants (e.g. a
    `ServiceAligner` running Module 3 live on G_{t-1}); WO_ALIGNMENT always uses lexical matching.
    """
    runner = make_runner(
        kg_fixture, variant, validation_config=validation_config, sources=stream.sources,
        extractor=PrecomputedExtractor(stream.extractions), aligner=aligner, alignments=stream.alignments,
        enrichment_config=enrichment_config, evolution_config=evolution_config, mesh=mesh, judge=judge,
    )
    for records in stream.cycles(n_cycles):
        report = runner.run_cycle(records)
        decided = runner.review(review, reviewer_id=reviewer_id) if review is not None else []
        if on_cycle is not None:
            on_cycle(report, decided)
    return ExperimentRun(variant, runner, experiment_metrics(runner, variant, stream.gold_alignment))
