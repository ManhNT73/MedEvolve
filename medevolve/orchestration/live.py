"""Modules 1/2 as the cycles see them: the real SQLite store + artifact store.

`ModuleStore` is the gate between Module 2 and modules 3–6. A document version is handed over only
when one of its extraction runs is COMPLETED and re-verified exactly as `medevolve.extraction verify`
does (`verify_result`: committed result + outbox event + input hashes). Everything else waits, with
its status and reasons: REVIEW_REQUIRED (some unit could not be confirmed; a reviewer retries it with
context, corrects or rejects it), PLANNED/RUNNING/RETRY_WAIT (not finished), BLOCKED_UPSTREAM/FAILED,
VERIFY_FAILED, or NOT_EXTRACTED (no run yet). There is no partial handoff: units that passed while
others wait stay staged inside Module 2 (spec M2 §4.17, `publish_partial_results=false`,
docs/decision-log.md 2026-11-25).

One run per document version: the latest generation (then the most recently finished) COMPLETED run.
The record text is the version's normalized text (the one Module 2's evidence offsets point into) and
`acquired_at` is Module 1's `fetched_at`.

Writes only go through Module 1/2's own code paths (acquisition runs, `consume_once`, the extraction
runtimes) and only when the store is opened writable. Read-only it never ACKs events nor calls a model.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from medevolve.domain.ports import SourceView
from medevolve.domain.schemas import ExtractionResult
from medevolve.orchestration.batching import AcquiredRecord
from medevolve.orchestration.stream import RecordStream

RUNNABLE = ("PLANNED", "RUNNING", "RETRY_WAIT")


@dataclass
class WaitingVersion:
    """A document version Module 1 handed off whose extraction is not (yet) a verified, complete result."""

    document_version_id: str
    document_id: str
    source_id: str
    acquired_at: str
    status: str  # NOT_EXTRACTED | PLANNED | RUNNING | RETRY_WAIT | REVIEW_REQUIRED | ... | VERIFY_FAILED
    extraction_run_id: str | None = None
    unresolved_units: int | None = None
    reasons: list[str] = field(default_factory=list)  # open review reasons / stop reason, "CODE×n"

    @property
    def order_key(self) -> tuple[str, str]:
        return (self.acquired_at, self.document_version_id)


@dataclass
class StoreView:
    ready: dict[str, tuple[AcquiredRecord, ExtractionResult]] = field(default_factory=dict)
    waiting: dict[str, WaitingVersion] = field(default_factory=dict)
    sources: dict[str, SourceView] = field(default_factory=dict)
    used: list[dict[str, str]] = field(default_factory=list)  # extraction run → document version
    skipped: list[dict[str, str]] = field(default_factory=list)  # run id + verification failure
    not_completed: dict[str, int] = field(default_factory=dict)  # run status → number of runs

    def order_keys(self) -> list[tuple[str, str]]:
        """Every handed-off version (ready or waiting), in acquisition order."""
        return sorted([r.order_key for r, _ in self.ready.values()] + [w.order_key for w in self.waiting.values()])


class ModuleStore:
    def __init__(self, state: Any, artifacts: Any, experiment: Any, profile: Any, *,
                 source_ids: set[str] | None = None, variants: set[str] | None = None,
                 fetched_after: str | None = None, version_ids: set[str] | None = None,
                 exclude_version_ids: set[str] | None = None):
        """`fetched_after` (ISO timestamp): only versions fetched at or after it are handed off or extracted
        (e.g. a run that must not touch documents acquired before it started). `version_ids` /
        `exclude_version_ids`: only / all but these document versions (e.g. one article first, then the rest
        on the KG it produced)."""
        from medevolve.extraction.repository import ExtractionRepository

        self.state, self.artifacts, self.experiment, self.profile = state, artifacts, experiment, profile
        self.source_ids, self.variants, self.fetched_after = source_ids, variants, fetched_after
        self.version_ids, self.exclude_version_ids = version_ids, exclude_version_ids or set()
        self.repository = ExtractionRepository(state, artifacts)
        self.acquisition_pipeline: Any = None  # Module 1 `Pipeline`, created on first `acquire`

    @classmethod
    def open(cls, experiment_config: Any = "configs/experiment.yaml",
             extraction_profile: Any = "configs/extraction/medical-vi-zh-v1.yaml", *, writable: bool = False,
             **kwargs: Any) -> ModuleStore:
        from medevolve.extraction.config import load_profile
        from medevolve.ingestion.config import load_experiment
        from medevolve.ingestion.storage import ArtifactStore, State

        config = load_experiment(experiment_config) if isinstance(experiment_config, (str, Path)) else experiment_config
        profile = load_profile(extraction_profile) if isinstance(extraction_profile, (str, Path)) else extraction_profile
        if not writable and not Path(config.state_db).exists():
            raise FileNotFoundError(f"Module 1/2 state DB not found: {config.state_db} (run `medevolve.ingestion` first)")
        state = State(config.state_db, read_only=not writable)
        return cls(state, ArtifactStore(config.artifact_root), config, profile, **kwargs)

    @property
    def writable(self) -> bool:
        return not self.state.read_only

    def close(self) -> None:
        self.state.close()

    # -------------------------------------------------------------- read side

    def view(self) -> StoreView:
        from medevolve.extraction.errors import ExtractionError
        from medevolve.extraction.intake import verify_input
        from medevolve.extraction.reporting import historical_profile, verify_result
        from medevolve.ingestion.models import Source

        state, view = self.state, StoreView()
        runs_of: dict[str, list[dict]] = {}
        for row in state.rows(
            "SELECT run_id, document_version_id, status, variant, generation, finished_at, created_at, checkpoint "
            "FROM extraction_runs ORDER BY document_version_id, generation DESC, finished_at DESC, created_at DESC"
        ):
            if self.variants and row["variant"] not in self.variants:
                continue
            runs_of.setdefault(row["document_version_id"], []).append(row)
            if row["status"] != "COMPLETED":
                view.not_completed[row["status"]] = view.not_completed.get(row["status"], 0) + 1

        for row in state.rows(
            "SELECT v.document_version_id, v.payload, d.source_id FROM document_versions v "
            "JOIN documents d ON d.document_id=v.document_id ORDER BY v.document_version_id"
        ):
            if self.source_ids and row["source_id"] not in self.source_ids:
                continue
            payload = json.loads(row["payload"])
            if self.fetched_after and payload["fetched_at"] < self.fetched_after:
                continue
            version_id = row["document_version_id"]
            if (self.version_ids is not None and version_id not in self.version_ids) or version_id in self.exclude_version_ids:
                continue
            runs = runs_of.get(version_id, [])
            completed = next((r for r in runs if r["status"] == "COMPLETED"), None)
            waiting = WaitingVersion(version_id, payload["document_id"], row["source_id"], payload["fetched_at"],
                                     "NOT_EXTRACTED")
            if completed is not None:
                run_id = completed["run_id"]
                try:
                    result = verify_result(self.repository, run_id, self.profile)
                    run = self.repository.run(run_id)
                    verified = verify_input(state, self.artifacts, json.loads(run["input_snapshot"])["event"],
                                            historical_profile(run, self.profile), require_provider=False)
                    if result.document_version_id != version_id:
                        raise ExtractionError("DOCUMENT_VERSION_MISMATCH")
                except ExtractionError as exc:
                    view.skipped.append({"extraction_run_id": run_id, "reason": str(exc)})
                    waiting.status, waiting.extraction_run_id, waiting.reasons = "VERIFY_FAILED", run_id, [str(exc)]
                    view.waiting[version_id] = waiting
                    continue
                event = verified.event
                record = AcquiredRecord(
                    record_id=version_id, document_id=event.document_id, source_id=event.source_id,
                    language=event.language, acquired_at=event.fetched_at, text=verified.parsed.text,
                )
                view.ready[version_id] = (record, result)
                view.used.append({"extraction_run_id": run_id, "document_version_id": version_id,
                                  "variant": completed["variant"], "url": event.canonical_url})
                continue
            if runs:
                latest = max(runs, key=lambda r: (r["generation"], r["created_at"] or "", r["run_id"]))
                waiting.status, waiting.extraction_run_id = latest["status"], latest["run_id"]
                waiting.unresolved_units = state.one(
                    "SELECT COUNT(*) AS n FROM extraction_units WHERE run_id=? AND is_split_parent=0 "
                    "AND disposition NOT IN ('PASSED','EMPTY_VALID')", (latest["run_id"],))["n"]
                reasons = Counter(r["reason"] for r in state.rows(
                    "SELECT reason FROM extraction_review_tasks WHERE run_id=? AND status='OPEN'", (latest["run_id"],)))
                stop = json.loads(latest["checkpoint"] or "{}").get("stop_reason")
                if stop:
                    reasons[f"STOP:{stop}"] += 1
                waiting.reasons = [code if n == 1 else f"{code}×{n}" for code, n in sorted(reasons.items())]
            view.waiting[version_id] = waiting

        used_sources = {r.source_id for r, _ in view.ready.values()}
        for row in state.rows("SELECT config FROM sources"):
            source = Source.model_validate_json(row["config"])
            if source.source_id not in used_sources:
                continue
            policy = source.policy
            view.sources[source.source_id] = SourceView(
                source_id=source.source_id, trust_tier=source.trust_tier, approved=policy.approved,
                enabled=policy.enabled, allow_store=policy.allow_store, license_policy=policy.license_policy,
                # Independence between sources is not assessed yet: one cluster per publisher group if given.
                source_cluster_id=source.publisher_group,
            )
        return view

    # -------------------------------------------------------------- write side (Module 1/2 code paths)

    def _require_writable(self) -> None:
        if not self.writable:
            raise PermissionError("the Module 1/2 store is open read-only (replay mode)")

    def acquire(self, source_ids: list[str], *, mode: str = "incremental", variant: str = "ACQ-B0") -> list[dict[str, Any]]:
        """Module 1: one acquisition run per source (ACQ-B0 = deterministic baseline, no model call)."""
        from medevolve.ingestion.config import load_sources
        from medevolve.ingestion.controller import run_agent
        from medevolve.ingestion.network import AcquisitionError
        from medevolve.ingestion.reporting import run_report
        from medevolve.ingestion.runtime import Pipeline

        self._require_writable()
        out: list[dict[str, Any]] = []
        with self.state.runner_lock():
            if self.acquisition_pipeline is None:
                self.acquisition_pipeline = Pipeline(self.state, self.artifacts, self.experiment)
                for source in load_sources(self.experiment.registry):
                    self.acquisition_pipeline.register(source)
            pipeline = self.acquisition_pipeline
            for source_id in source_ids:
                try:
                    run_id = pipeline.create_run(source_id, mode, variant)
                    pipeline.baseline(run_id) if variant == "ACQ-B0" else run_agent(pipeline, run_id)
                    report = run_report(pipeline, run_id)
                    out.append({"source_id": source_id, "run_id": run_id, "status": report["status"],
                                "document_versions_observed": report["document_versions_observed"]})
                except AcquisitionError as exc:
                    out.append({"source_id": source_id, "status": "ERROR", "error_code": exc.code})
        return out

    def intake(self, *, variant: str = "EXT-FULL", limit: int = 100) -> dict[str, Any]:
        """Module 2 inbox: new `document.version.created` events -> planned runs (idempotent, no model call)."""
        self._require_writable()
        created = self.repository.consume_once(self.profile, limit=limit, variant=variant)
        lifecycle = self.repository.consume_lifecycle_once(self.profile, limit=limit, variant=variant)
        return {"accepted_run_ids": created["accepted_run_ids"], "rejected": created["rejected"],
                "lifecycle_events": lifecycle["processed_event_ids"]}

    def runnable(self, version_ids: set[str] | None = None) -> list[dict]:
        """Runs this store's profile may execute now, oldest first (see `_classify_runnable`)."""
        return self._classify_runnable(version_ids)[0]

    def _classify_runnable(self, version_ids: set[str] | None = None) -> tuple[list[dict], list[dict]]:
        """(eligible, skipped) among the unfinished runs (PLANNED/RUNNING/RETRY_WAIT, lease free).

        A run is pinned to the profile it was planned with; the runtime refuses any other
        (`EXTRACTION_PROFILE_CHANGED`). Such runs are skipped here, otherwise a run left over from an earlier
        profile would take the slot of a runnable one in every cycle. Among the runs of one version under
        this profile, only the highest generation is eligible: a reprocess supersedes its ancestors.
        Generations are compared within the profile only, so the first run of a new profile is not
        blocked by a higher generation planned under an older one.
        """
        from medevolve.extraction.repository import profile_hash

        rows = [r for r in self.state.rows(
            "SELECT run_id, document_version_id, variant, generation, profile_hash, status, lease_owner, lease_until, "
            "checkpoint FROM extraction_runs ORDER BY created_at, run_id")
            if (version_ids is None or r["document_version_id"] in version_ids)
            and (not self.variants or r["variant"] in self.variants)]
        expected = {v: profile_hash(self.profile, v) for v in {r["variant"] for r in rows}}
        newest: dict[tuple[str, str], int] = {}
        for r in rows:
            if r["profile_hash"] == expected[r["variant"]]:
                key = (r["document_version_id"], r["profile_hash"])
                newest[key] = max(newest.get(key, -1), r["generation"])
        now = self.repository.clock()
        eligible, skipped = [], []
        for r in rows:
            if r["status"] not in RUNNABLE or (r["lease_owner"] and r["lease_until"] and r["lease_until"] > now):
                continue
            if r["profile_hash"] != expected[r["variant"]]:
                reason = "EXTRACTION_PROFILE_CHANGED"
            elif r["generation"] < newest[(r["document_version_id"], r["profile_hash"])]:
                reason = f"SUPERSEDED_BY_GENERATION_{newest[(r['document_version_id'], r['profile_hash'])]}"
            else:
                eligible.append(r)
                continue
            skipped.append({"extraction_run_id": r["run_id"], "document_version_id": r["document_version_id"],
                            "variant": r["variant"], "status": f"SKIPPED:{reason}", "calls": 0, "reused_calls": 0})
        return eligible, skipped

    def execute(self, backend: Any, *, version_ids: set[str] | None = None, max_runs: int = 1,
                reuse_responses: bool = True) -> list[dict[str, Any]]:
        """Module 2: run up to `max_runs` runnable extraction runs with `backend`.

        With `reuse_responses`, a run that has no reuse setting yet replays validated responses already in
        the store for identical requests (`reuse.py`, scope "store"; zero cost, `accounting_status=REUSED`)
        and only calls the model on a miss. The profile's per-run budget caps the calls.

        Runs of another profile and superseded generations are reported as `SKIPPED:<reason>`; they and runs
        the runtime refuses before starting (`NOT_RUN:<code>`) do not use up `max_runs`.
        """
        from medevolve.extraction.adaptive import AdaptiveRuntime
        from medevolve.extraction.errors import ExtractionError
        from medevolve.extraction.runtime import BaselineRuntime

        self._require_writable()
        eligible, skipped = self._classify_runnable(version_ids)
        out: list[dict[str, Any]] = list(skipped)
        executed = 0
        for row in eligible:
            if executed >= max(0, max_runs):
                break
            run_id = row["run_id"]
            if reuse_responses and not json.loads(row["checkpoint"] or "{}").get("reuse_lineage"):
                with self.state.transaction():
                    self.state.db.execute("UPDATE extraction_runs SET checkpoint=json_set(checkpoint,'$.reuse_lineage',"
                                          "'store') WHERE run_id=?", (run_id,))
            runtime_type = BaselineRuntime if row["variant"] == "EXT-B1-DIRECT" else AdaptiveRuntime
            try:
                report = runtime_type(self.repository, self.profile, backend).run(run_id)
            except ExtractionError as exc:
                out.append({"extraction_run_id": run_id, "document_version_id": row["document_version_id"],
                            "variant": row["variant"], "status": f"NOT_RUN:{exc.code}", "calls": 0, "reused_calls": 0})
                continue
            executed += 1
            budget = report.get("budget") or {}
            out.append({"extraction_run_id": run_id, "document_version_id": row["document_version_id"],
                        "variant": row["variant"], "status": report["status"], "calls": budget.get("calls", 0),
                        "reused_calls": budget.get("reused_calls", 0)})
        return out


# ------------------------------------------------------------------ record streams


@dataclass
class StoreReadReport:
    used: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    not_completed: dict[str, int] = field(default_factory=dict)
    waiting: list[dict[str, Any]] = field(default_factory=list)


def stream_from_extraction_store(
    *,
    experiment_config: Any = "configs/experiment.yaml",  # path or loaded `Experiment`
    extraction_profile: Any = "configs/extraction/medical-vi-zh-v1.yaml",  # path or `LoadedProfile`
    mesh_snapshot_id: str | None = None,
    source_ids: set[str] | None = None,
    variants: set[str] | None = None,
) -> tuple[RecordStream, StoreReadReport]:
    """Snapshot of the store as a record stream: verified complete extractions only (read-only)."""
    store = ModuleStore.open(experiment_config, extraction_profile, source_ids=source_ids, variants=variants)
    try:
        view = store.view()
    finally:
        store.close()
    ready = sorted(view.ready.values(), key=lambda item: item[0].order_key)
    report = StoreReadReport(used=view.used, skipped=view.skipped, not_completed=view.not_completed,
                             waiting=[asdict(w) for w in sorted(view.waiting.values(), key=lambda w: w.order_key)])
    return RecordStream(mesh_snapshot_id=mesh_snapshot_id, sources=list(view.sources.values()),
                        records=[r for r, _ in ready], extractions=[e for _, e in ready],
                        alignments={}), report


def stream_to_json(stream: RecordStream, *, note: str) -> dict:
    """Same format as `load_stream` reads, so a live run can be replayed with scripts/run_cycles.py."""
    return {
        "_note": note,
        "mesh_snapshot_id": stream.mesh_snapshot_id,
        "sources": [asdict(s) for s in stream.sources],
        "records": [asdict(r) for r in stream.records],
        "cycles": stream.cycle_ids,
        "extractions": [e.model_dump(mode="json") for e in stream.extractions],
        "alignments": {k: [a.model_dump(mode="json") for a in v] for k, v in stream.alignments.items()},
        "gold_alignment": stream.gold_alignment,
    }
