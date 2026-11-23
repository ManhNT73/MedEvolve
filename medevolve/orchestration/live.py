"""Read what Module 1/2 actually persisted (SQLite + artifact store) as a cycle-runner record stream.

Each COMPLETED extraction run is re-verified exactly as `medevolve.extraction verify` does
(`verify_result`: committed result + outbox event + input hashes) before it is used, so nothing
unverified enters the cycles. One run per document version: the latest generation (then the most
recently finished). The record text is the version's normalized text — the one Module 2's evidence
offsets point into — and `acquired_at` is Module 1's `fetched_at`.

Read-only: opens the DB in read-only mode, never ACKs events, never calls a model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from medevolve.domain.ports import SourceView
from medevolve.domain.schemas import ExtractionResult
from medevolve.orchestration.batching import AcquiredRecord
from medevolve.orchestration.stream import RecordStream


@dataclass
class StoreReadReport:
    used: list[dict[str, str]] = field(default_factory=list)  # extraction run → document version
    skipped: list[dict[str, str]] = field(default_factory=list)  # run id + reason
    not_completed: dict[str, int] = field(default_factory=dict)  # status → number of runs


def stream_from_extraction_store(
    *,
    experiment_config: Any = "configs/experiment.yaml",  # path or loaded `Experiment`
    extraction_profile: Any = "configs/extraction/medical-vi-zh-v1.yaml",  # path or `LoadedProfile`
    mesh_snapshot_id: str | None = None,
    source_ids: set[str] | None = None,
    variants: set[str] | None = None,
) -> tuple[RecordStream, StoreReadReport]:
    from medevolve.extraction.config import load_profile
    from medevolve.extraction.errors import ExtractionError
    from medevolve.extraction.intake import verify_input
    from medevolve.extraction.reporting import historical_profile, verify_result
    from medevolve.extraction.repository import ExtractionRepository
    from medevolve.ingestion.config import load_experiment
    from medevolve.ingestion.models import Source
    from medevolve.ingestion.storage import ArtifactStore, State

    config = load_experiment(experiment_config) if isinstance(experiment_config, (str, Path)) else experiment_config
    profile = load_profile(extraction_profile) if isinstance(extraction_profile, (str, Path)) else extraction_profile
    if not Path(config.state_db).exists():
        raise FileNotFoundError(f"Module 1/2 state DB not found: {config.state_db} (run `medevolve.ingestion` first)")
    state = State(config.state_db, read_only=True)
    report = StoreReadReport()
    try:
        repository = ExtractionRepository(state, ArtifactStore(config.artifact_root))
        rows = state.db.execute(
            "SELECT run_id, document_version_id, status, variant, generation, finished_at FROM extraction_runs "
            "ORDER BY document_version_id, generation DESC, finished_at DESC"
        ).fetchall()
        chosen: dict[str, str] = {}
        for row in rows:
            if variants and row["variant"] not in variants:
                continue
            if row["status"] != "COMPLETED":
                report.not_completed[row["status"]] = report.not_completed.get(row["status"], 0) + 1
                continue
            chosen.setdefault(row["document_version_id"], row["run_id"])

        records: list[AcquiredRecord] = []
        extractions: list[ExtractionResult] = []
        used_sources: set[str] = set()
        for version_id, run_id in sorted(chosen.items()):
            run = repository.run(run_id)
            try:
                result = verify_result(repository, run_id, profile)
                verified = verify_input(state, repository.artifacts, json.loads(run["input_snapshot"])["event"],
                                        historical_profile(run, profile), require_provider=False)
            except ExtractionError as exc:
                report.skipped.append({"extraction_run_id": run_id, "reason": str(exc)})
                continue
            event = verified.event
            if source_ids and event.source_id not in source_ids:
                continue
            if result.document_version_id != version_id:
                report.skipped.append({"extraction_run_id": run_id, "reason": "DOCUMENT_VERSION_MISMATCH"})
                continue
            records.append(AcquiredRecord(
                record_id=version_id, document_id=event.document_id, source_id=event.source_id,
                language=event.language, acquired_at=event.fetched_at, text=verified.parsed.text,
            ))
            extractions.append(result)
            used_sources.add(event.source_id)
            report.used.append({"extraction_run_id": run_id, "document_version_id": version_id,
                                "variant": run["variant"], "url": event.canonical_url})

        sources: list[SourceView] = []
        for row in state.db.execute("SELECT config FROM sources").fetchall():
            source = Source.model_validate_json(row["config"])
            if source.source_id not in used_sources:
                continue
            policy = source.policy
            sources.append(SourceView(
                source_id=source.source_id, trust_tier=source.trust_tier, approved=policy.approved,
                enabled=policy.enabled, allow_store=policy.allow_store, license_policy=policy.license_policy,
                # Independence between sources is not assessed yet: one cluster per publisher group if given.
                source_cluster_id=source.publisher_group,
            ))
    finally:
        state.db.close()
    return RecordStream(mesh_snapshot_id=mesh_snapshot_id, sources=sources, records=records,
                        extractions=extractions, alignments={}), report


def stream_to_json(stream: RecordStream, *, note: str) -> dict:
    """Same format as `load_stream` reads, so a live run can be replayed with scripts/run_cycles.py."""
    from dataclasses import asdict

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
