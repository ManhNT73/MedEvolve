"""Record-stream fixtures for chronological replays (paper setup: records replayed over T cycles).

Format (JSON):
{
  "mesh_snapshot_id": "...",
  "sources": [<SourceView fields>],
  "records": [{"record_id", "document_id", "source_id", "language", "acquired_at", "text"}],
  "cycles": [["record ids of cycle 1"], ...],          # optional: else split evenly by time
  "extractions": [<ExtractionResult 2.0>],             # Module 2 outputs, one per extracted record
  "alignments": {"<extraction_run_id>": [<AlignmentResult>]},  # Module 3 outputs (FULL variant)
  "gold_alignment": [{"document_version_id", "mention_id", "language", "gold"}]   # optional
}
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from medevolve.domain.ports import SourceView
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.orchestration.batching import AcquiredRecord, split_into_cycles


@dataclass
class RecordStream:
    mesh_snapshot_id: str | None
    sources: list[SourceView]
    records: list[AcquiredRecord]
    extractions: list[ExtractionResult]
    alignments: dict[str, list[AlignmentResult]]
    cycle_ids: list[list[str]] = field(default_factory=list)
    gold_alignment: list[dict[str, Any]] = field(default_factory=list)

    def cycles(self, n_cycles: int | None = None) -> list[list[AcquiredRecord]]:
        if n_cycles is None and self.cycle_ids:
            by_id = {r.record_id: r for r in self.records}
            return [[by_id[i] for i in ids] for ids in self.cycle_ids]
        return split_into_cycles(self.records, n_cycles or 1)


def load_stream(path: str | Path) -> RecordStream:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return RecordStream(
        mesh_snapshot_id=data.get("mesh_snapshot_id"),
        sources=[SourceView(**s) for s in data.get("sources", [])],
        records=[AcquiredRecord(**r) for r in data["records"]],
        extractions=[ExtractionResult.model_validate(e) for e in data.get("extractions", [])],
        alignments={k: [AlignmentResult.model_validate(a) for a in v] for k, v in data.get("alignments", {}).items()},
        cycle_ids=data.get("cycles", []),
        gold_alignment=data.get("gold_alignment", []),
    )
