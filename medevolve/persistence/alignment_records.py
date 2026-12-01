"""Module 3 decisions kept between experiment replays (`alignment_runs`, §10.5, as a JSONL file).

In one history of the graph a KG revision number identifies the graph, so `alignment_key` (which
holds `kg_revision`) identifies the candidate sets. An experiment replayed with different reviewer
decisions has several histories: the same revision number can stand for different local layers. The
records are therefore namespaced by the *content* of the local layer the alignment read
(`graph_content_digest`): a replay of a recorded cycle gets back exactly the recorded decisions —
including DEGRADED ones from a provider error — without asking a model, and a different graph never
reuses them.

The file is append-only. A record is never replaced, except a DEGRADED one (adjudicator failed:
provider error, request cap) when the store is opened with `retry_degraded=True`: that mention is
decided again and the new record is appended (on load, a non-degraded record wins, else the last).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from medevolve.alignment.records import AlignmentRunRecord
from medevolve.domain.enums import AlignmentStatus
from medevolve.domain.evolution import NodeLabel
from medevolve.domain.hashing import stable_hash

_MESH_LABELS = frozenset({NodeLabel.MESH_RECORD.value, NodeLabel.MESH_TERM.value})


def graph_content_digest(kg: Any) -> str:
    """Revision + every local node and every edge touching one (official MeSH is pinned separately)."""
    state = getattr(kg, "state", None)
    if state is None:  # a fixture snapshot: one history only
        return stable_hash({"revision": kg.revision, "mesh_snapshot_id": kg.mesh_snapshot_id})
    # Official entries live in their own (read-only) layer: only the local layer is scanned.
    nodes = sorted([list(k), v] for k, v in state.nodes.local.items() if k[0] not in _MESH_LABELS)
    edges = sorted([[etype, list(src), list(tgt)], props] for (etype, src, tgt), props in state.edges.local.items()
                   if src[0] not in _MESH_LABELS or tgt[0] not in _MESH_LABELS)
    return stable_hash({"revision": state.revision, "mesh_snapshot_id": state.mesh_snapshot_id,
                        "nodes": nodes, "edges": edges})


class AlignmentRecordStore:
    """Records by (namespace, alignment_key); `path=None` keeps them in memory only."""

    def __init__(self, path: str | Path | None = None, *, retry_degraded: bool = False):
        self.path = Path(path) if path is not None else None
        self.retry_degraded = retry_degraded
        self._records: dict[tuple[str, str], AlignmentRunRecord] = {}
        self._lock = threading.Lock()
        self.loaded = 0
        if self.path is not None and self.path.exists():
            with self.path.open(encoding="utf-8") as fh:
                for n, line in enumerate(fh, start=1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        record = AlignmentRunRecord.model_validate(row["record"])
                    except (json.JSONDecodeError, KeyError, ValueError) as exc:
                        raise ValueError(f"{self.path}:{n}: not an alignment record ({exc})") from exc
                    key = (row["namespace"], record.alignment_key)
                    if key not in self._records or _degraded(self._records[key]):
                        self._records[key] = record
            self.loaded = len(self._records)

    def __len__(self) -> int:
        return len(self._records)

    def view(self, namespace: str) -> NamespacedAlignmentRepository:
        return NamespacedAlignmentRepository(self, namespace)

    def degraded(self) -> int:
        return sum(_degraded(r) for r in self._records.values())

    def _lookup(self, namespace: str, alignment_key: str) -> AlignmentRunRecord | None:
        record = self._records.get((namespace, alignment_key))
        if record is not None and self.retry_degraded and _degraded(record):
            return None
        return record

    def _save(self, namespace: str, record: AlignmentRunRecord) -> tuple[AlignmentRunRecord, bool]:
        key = (namespace, record.alignment_key)
        with self._lock:  # Module 3 decides the mentions of a document in parallel threads
            existing = self._lookup(namespace, record.alignment_key)
            if existing is not None:
                return existing, False
            self._records[key] = record
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"namespace": namespace, "record": record.model_dump(mode="json")},
                                        ensure_ascii=False, sort_keys=True) + "\n")
            return record, True


class NamespacedAlignmentRepository:
    """`AlignmentRepository` over one graph content (what `AlignmentService` reads and writes)."""

    def __init__(self, store: AlignmentRecordStore, namespace: str):
        self.store, self.namespace = store, namespace
        self.replayed = self.created = 0

    def _mine(self) -> list[AlignmentRunRecord]:
        return [r for (ns, _), r in self.store._records.items() if ns == self.namespace]

    def __len__(self) -> int:
        return len(self._mine())

    def all(self) -> list[AlignmentRunRecord]:
        return self._mine()

    def get(self, alignment_run_id: str) -> AlignmentRunRecord | None:
        return next((r for r in self._mine() if r.result.alignment_run_id == alignment_run_id), None)

    def get_by_key(self, alignment_key: str) -> AlignmentRunRecord | None:
        record = self.store._lookup(self.namespace, alignment_key)
        if record is not None:
            self.replayed += 1
        return record

    def save(self, record: AlignmentRunRecord) -> tuple[AlignmentRunRecord, bool]:
        saved, created = self.store._save(self.namespace, record)
        self.created += created
        return saved, created

    def for_extraction(self, extraction_run_id: str) -> list[AlignmentRunRecord]:
        return [r for r in self._mine() if r.request.extraction_run_id == extraction_run_id]


def _degraded(record: AlignmentRunRecord) -> bool:
    return record.result.alignment_status is AlignmentStatus.DEGRADED
