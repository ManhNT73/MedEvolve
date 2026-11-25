"""Cycle orchestration of the paper (§2): acquisition batches B_t, sequential validation and
application in dependency order, graph versions (t, j), statement deltas and invariant checks.

Entry point: `CycleRunner`. Modules 1–6 keep their own contracts; this package only decides *what
runs when* (the paper's semantics), on the in-memory stores that stand in for PostgreSQL/Neo4j.
"""

from medevolve.orchestration.batching import (
    AcquiredRecord,
    ContentKeyIndex,
    DuplicateEntry,
    ExtractionBatch,
    content_key,
    split_into_cycles,
)
from medevolve.orchestration.cycle import (
    CycleReport,
    CycleRunner,
    CycleStep,
    PrecomputedAligner,
    PrecomputedExtractor,
    ServiceAligner,
    anchor_problems,
    approve_all,
    handoff_problems,
)

__all__ = [
    "AcquiredRecord",
    "ContentKeyIndex",
    "CycleReport",
    "CycleRunner",
    "CycleStep",
    "DuplicateEntry",
    "ExtractionBatch",
    "PrecomputedAligner",
    "PrecomputedExtractor",
    "ServiceAligner",
    "anchor_problems",
    "approve_all",
    "content_key",
    "handoff_problems",
    "split_into_cycles",
]
