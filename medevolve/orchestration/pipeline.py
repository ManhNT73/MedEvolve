"""Modules 1–6 in one cycle loop over the real Module 1/2 store (paper §2, spec §3.4).

Cycle t:

1. Module 1 (optional): one acquisition run per selected source; new versions emit
   `document.version.created` into the store's outbox.
2. Module 2 intake: unseen events -> planned extraction runs (idempotent `run_key`: the same version,
   input and profile never get a second run). Then, if a backend is given, up to N runnable runs are
   executed for the versions due in this cycle; validated responses already in the store are replayed
   first for identical requests (`reuse.py`, scope "store"), so only new questions reach the model.
3. Handoff gate (`ModuleStore`): a version due in this cycle enters modules 3–6 only if its extraction
   run is COMPLETED and verified. Others are reported as `waiting` with status and review reasons and
   enter the first later cycle in which they are complete (`delay_cycles` in `entered`). No partial
   result is handed over. A version that completes after a newer version of the same document already
   entered is `obsolete` (it would never be current) and is not handed over.
4. Modules 3–6: `CycleRunner.run_cycle` on this cycle's records (G_{t-1} -> G_t).

"Due" is decided by acquisition time: without acquisition the handed-off versions are cut into T
contiguous cycles by `fetched_at` (chronological replay); with acquisition every cycle takes what
the store holds after that cycle's Module 1 run.

Nothing here calls a model on its own: model calls happen only inside Module 2 runs (when a backend is
passed) and inside the aligner/judge the runner was built with (their caches and caps apply).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from medevolve.domain.schemas import ExtractionResult
from medevolve.orchestration.batching import AcquiredRecord
from medevolve.orchestration.cycle import CycleReport, CycleRunner, PrecomputedExtractor, ReviewPolicy
from medevolve.orchestration.live import ModuleStore, WaitingVersion

Cutoff = tuple[str, str] | None  # order key (acquired_at, version id) of the last version due; None = all


@dataclass
class PipelineCycleReport:
    cycle: int
    cutoff: Cutoff
    acquisition: list[dict[str, Any]] = field(default_factory=list)  # Module 1 runs
    intake: dict[str, Any] = field(default_factory=dict)  # Module 2 inbox
    # Module 2 runs executed, plus runs skipped (`SKIPPED:*`, other profile / superseded) or refused (`NOT_RUN:*`)
    extraction: list[dict[str, Any]] = field(default_factory=list)
    entered: list[dict[str, Any]] = field(default_factory=list)  # versions handed to modules 3–6
    waiting: list[WaitingVersion] = field(default_factory=list)  # due, not complete: NOT handed over
    obsolete: list[dict[str, Any]] = field(default_factory=list)
    report: CycleReport | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "cycle": self.cycle,
            "m1_runs": len(self.acquisition),
            "m2_runs": sum(not r["status"].startswith(("SKIPPED:", "NOT_RUN:")) for r in self.extraction),
            "m2_calls": sum(r.get("calls", 0) for r in self.extraction),
            "m2_reused_calls": sum(r.get("reused_calls", 0) for r in self.extraction),
            "entered": len(self.entered),
            "entered_late": sum(e["delay_cycles"] > 0 for e in self.entered),
            "waiting_extraction": len(self.waiting),
            "obsolete": len(self.obsolete),
            "modules_3_6": self.report.summary() if self.report else None,
        }

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["report"] = self.report.summary() if self.report else None
        return data


def time_cutoffs(order_keys: list[tuple[str, str]], n_cycles: int) -> list[Cutoff]:
    """Cut the handed-off versions (in acquisition order) into n contiguous cycles, like `split_into_cycles`;
    returns the order key of the last version of each cycle (an empty cycle repeats the previous cutoff)."""
    if n_cycles < 1:
        raise ValueError("n_cycles must be >= 1")
    ordered = sorted(order_keys)
    size, extra = divmod(len(ordered), n_cycles)
    cutoffs: list[Cutoff] = []
    end, last = 0, ("", "")
    for i in range(n_cycles):
        end += size + (1 if i < extra else 0)
        if end:
            last = ordered[end - 1]
        cutoffs.append(last)
    return cutoffs


class CyclePipeline:
    def __init__(
        self,
        store: ModuleStore,
        runner: CycleRunner,
        *,
        acquire_sources: list[str] = (),
        acquire_mode: str = "incremental",
        acquire_variant: str = "ACQ-B0",
        extraction_backend: Any = None,
        extraction_runs_per_cycle: int = 0,
        intake_variant: str = "EXT-FULL",
        reuse_responses: bool = True,
    ):
        if not isinstance(runner.extractor, PrecomputedExtractor):
            raise TypeError("the runner must read Module 2 results through a PrecomputedExtractor")
        if (acquire_sources or extraction_runs_per_cycle) and not store.writable:
            raise PermissionError("acquisition / extraction need the Module 1/2 store opened writable")
        self.store, self.runner = store, runner
        self.acquire_sources, self.acquire_mode, self.acquire_variant = list(acquire_sources), acquire_mode, acquire_variant
        self.extraction_backend, self.extraction_runs_per_cycle = extraction_backend, extraction_runs_per_cycle
        self.intake_variant, self.reuse_responses = intake_variant, reuse_responses
        self.entered_in: dict[str, int] = {}  # version id -> cycle in which it entered modules 3–6
        self.first_due: dict[str, int] = {}  # version id -> first cycle in which it was due
        self.obsolete: set[str] = set()
        self.records: dict[str, AcquiredRecord] = {}
        self.extractions: dict[str, ExtractionResult] = {}
        self.reports: list[PipelineCycleReport] = []

    def plan(self, n_cycles: int) -> list[Cutoff]:
        if self.acquire_sources:
            return [None] * n_cycles
        return time_cutoffs(self.store.view().order_keys(), n_cycles)

    def run(self, n_cycles: int, *, review: ReviewPolicy | None = None, reviewer_id: str = "reviewer",
            extra_review_cycle: bool | int = False,
            on_cycle: Callable[[PipelineCycleReport, list], None] | None = None) -> list[PipelineCycleReport]:
        """`review` = reviewers between cycles; `extra_review_cycle` adds last cycles without Module 1/2
        work (True = 1, an int = that many), so proposals approved after the final batch are applied; more
        than one is needed when an applied CREATE unblocks proposals that are then reviewed (LINK_RELATION)."""
        cutoffs = self.plan(n_cycles)
        tail = cutoffs[-1] if cutoffs else None
        steps = [(c, True) for c in cutoffs] + [(tail, False)] * int(extra_review_cycle)
        for cutoff, upstream_work in steps:
            report = self.run_cycle(cutoff, upstream_work=upstream_work)
            decided = self.runner.review(review, reviewer_id=reviewer_id) if review is not None else []
            if on_cycle is not None:
                on_cycle(report, decided)
        return self.reports

    def run_cycle(self, cutoff: Cutoff = None, *, upstream_work: bool = True) -> PipelineCycleReport:
        t = len(self.reports) + 1
        out = PipelineCycleReport(cycle=t, cutoff=cutoff)
        due = (lambda key: True) if cutoff is None else (lambda key: key <= cutoff)

        # 1. Module 1.
        if upstream_work and self.acquire_sources:
            out.acquisition = self.store.acquire(self.acquire_sources, mode=self.acquire_mode, variant=self.acquire_variant)
        # 2. Module 2: inbox, then the runnable runs of the versions due now.
        if upstream_work and self.store.writable:
            out.intake = self.store.intake(variant=self.intake_variant)
        view = self.store.view()
        if upstream_work and self.extraction_backend is not None and self.extraction_runs_per_cycle > 0:
            due_waiting = {v for v, w in view.waiting.items()
                           if v not in self.entered_in and v not in self.obsolete and due(w.order_key)}
            if due_waiting:
                out.extraction = self.store.execute(self.extraction_backend, version_ids=due_waiting,
                                                    max_runs=self.extraction_runs_per_cycle,
                                                    reuse_responses=self.reuse_responses)
                view = self.store.view()

        # 3. Handoff gate: complete, verified results only.
        newest_entered: dict[str, tuple[str, str]] = {}
        for version_id in self.entered_in:
            record = self.records[version_id]
            newest_entered[record.document_id] = max(newest_entered.get(record.document_id, ("", "")), record.order_key)
        batch: list[AcquiredRecord] = []
        for version_id, (record, extraction) in sorted(view.ready.items(), key=lambda kv: kv[1][0].order_key):
            if version_id in self.entered_in or version_id in self.obsolete or not due(record.order_key):
                continue
            self.first_due.setdefault(version_id, t)
            if newest_entered.get(record.document_id, ("", "")) > record.order_key:
                self.obsolete.add(version_id)
                out.obsolete.append({"document_version_id": version_id, "document_id": record.document_id,
                                     "reason": "NEWER_VERSION_ALREADY_ENTERED"})
                continue
            batch.append(record)
            self.records[version_id], self.extractions[version_id] = record, extraction
            self.runner.extractor.add(extraction)
            self.entered_in[version_id] = t
            out.entered.append({"document_version_id": version_id, "extraction_run_id": extraction.extraction_run_id,
                                "due_cycle": self.first_due[version_id], "delay_cycles": t - self.first_due[version_id]})
        for version_id, waiting in sorted(view.waiting.items(), key=lambda kv: kv[1].order_key):
            if version_id in self.obsolete or not due(waiting.order_key):
                continue
            self.first_due.setdefault(version_id, t)
            if newest_entered.get(waiting.document_id, ("", "")) > waiting.order_key:
                self.obsolete.add(version_id)
                out.obsolete.append({"document_version_id": version_id, "document_id": waiting.document_id,
                                     "reason": "NEWER_VERSION_ALREADY_ENTERED", "status": waiting.status})
                continue
            out.waiting.append(waiting)
        for source in view.sources.values():
            if self.runner.upstream.get_source(source.source_id) is None:
                self.runner.upstream.add_source(source)

        # 4. Modules 3–6.
        out.report = self.runner.run_cycle(batch, cycle=t)
        self.reports.append(out)
        return out
