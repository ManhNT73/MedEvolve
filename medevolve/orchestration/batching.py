"""Extraction batches B_t from the acquired records X_t (paper §2 "Continual Multilingual Acquisition").

* Each record x has a source, language, acquisition time, document version and parsed text of
  length L_x (Unicode code points of Module 1's normalized text — the space evidence offsets live in).
* Content key c(x): SHA-256 of the text after format normalization (NFKC, whitespace collapsed).
  Using the hash instead of the text itself is equivalent for equality and keeps K_t small.
* Records are ordered by acquisition time, ties broken by the stable record id. Scanning X_t in that
  order, the first record of each key absent from K_{t-1} is retained; B_t is the retained records in
  that order. K_t = K_{t-1} ∪ {c(x) | x ∈ X_t}.
* Every other record is a duplicate: its provenance goes to an auxiliary index (which record it
  copies, from which source, when) — stored records are not modified and nothing is re-extracted.

This is a cross-source layer on top of Module 1, which versions each document on its own (a page
whose content did not change produces no new version, §4.11) and only *notes* exact copies across
documents (EXACT_COPY_CANDIDATE). Near-duplicates are not dropped here; validation does not count
them as independent corroboration (validation.gates.independent_groups).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from medevolve.domain.hashing import sha256_hex
from medevolve.domain.normalization import normalize_text

DuplicateReason = Literal["SEEN_IN_EARLIER_CYCLE", "DUPLICATE_IN_BATCH"]


def content_key(text: str) -> str:
    """c(x): format-normalized text, hashed."""
    return sha256_hex(normalize_text(text))


@dataclass(frozen=True)
class AcquiredRecord:
    """One record of X_t: a document version delivered by Module 1, with its normalized text."""

    record_id: str  # document_version_id
    document_id: str
    source_id: str
    language: str
    acquired_at: str  # ISO-8601 UTC, same format for every record (lexicographic order = time order)
    text: str

    @property
    def length(self) -> int:
        """L_x in Unicode code points."""
        return len(self.text)

    @property
    def order_key(self) -> tuple[str, str]:
        return (self.acquired_at, self.record_id)

    @property
    def content_key(self) -> str:
        return content_key(self.text)


@dataclass(frozen=True)
class DuplicateEntry:
    """Provenance of a record that was not extracted because its content key was already seen."""

    record_id: str
    content_key: str
    canonical_record_id: str
    cycle: int
    reason: DuplicateReason
    source_id: str
    document_id: str
    acquired_at: str


@dataclass(frozen=True)
class ExtractionBatch:
    cycle: int
    records: tuple[AcquiredRecord, ...]  # B_t, in acquisition order
    duplicates: tuple[DuplicateEntry, ...]
    keys_added: tuple[str, ...]  # {c(x) | x ∈ X_t} \ K_{t-1}

    @property
    def record_ids(self) -> list[str]:
        return [r.record_id for r in self.records]


@dataclass
class ContentKeyIndex:
    """K_t (content key -> the record that introduced it) plus the auxiliary duplicate index."""

    first_record: dict[str, str] = field(default_factory=dict)
    duplicates: list[DuplicateEntry] = field(default_factory=list)
    committed_cycles: list[int] = field(default_factory=list)

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(self.first_record)

    def plan(self, cycle: int, records: Iterable[AcquiredRecord]) -> ExtractionBatch:
        """B_t for X_t against K_{t-1}. Pure: K is only updated by `commit` after processing."""
        ordered = sorted(records, key=lambda r: r.order_key)
        ids = [r.record_id for r in ordered]
        if len(ids) != len(set(ids)):
            raise ValueError(f"cycle {cycle}: duplicate record ids in X_t")
        retained: list[AcquiredRecord] = []
        duplicates: list[DuplicateEntry] = []
        first_in_batch: dict[str, str] = {}
        for record in ordered:
            key = record.content_key
            canonical, reason = None, None
            if key in self.first_record:
                canonical, reason = self.first_record[key], "SEEN_IN_EARLIER_CYCLE"
            elif key in first_in_batch:
                canonical, reason = first_in_batch[key], "DUPLICATE_IN_BATCH"
            if canonical is None:
                first_in_batch[key] = record.record_id
                retained.append(record)
            else:
                duplicates.append(DuplicateEntry(record.record_id, key, canonical, cycle, reason,  # type: ignore[arg-type]
                                                 record.source_id, record.document_id, record.acquired_at))
        return ExtractionBatch(cycle, tuple(retained), tuple(duplicates), tuple(first_in_batch))

    def commit(self, batch: ExtractionBatch) -> None:
        """K_t = K_{t-1} ∪ {c(x) | x ∈ X_t}; duplicates' provenance logged. Idempotent per cycle."""
        if batch.cycle in self.committed_cycles:
            return
        for record in batch.records:
            self.first_record.setdefault(record.content_key, record.record_id)
        self.duplicates.extend(batch.duplicates)
        self.committed_cycles.append(batch.cycle)

    def duplicates_of(self, record_id: str) -> list[DuplicateEntry]:
        return [d for d in self.duplicates if d.canonical_record_id == record_id]

    # ------------------------------------------------------------ persistence

    def to_json(self) -> dict:
        return {"first_record": self.first_record, "duplicates": [asdict(d) for d in self.duplicates],
                "committed_cycles": self.committed_cycles}

    @classmethod
    def from_json(cls, data: dict) -> ContentKeyIndex:
        return cls(dict(data.get("first_record", {})), [DuplicateEntry(**d) for d in data.get("duplicates", [])],
                   list(data.get("committed_cycles", [])))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_json(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def split_into_cycles(records: Iterable[AcquiredRecord], n_cycles: int) -> list[list[AcquiredRecord]]:
    """Chronological replay (paper setup): records in acquisition order, cut into n contiguous cycles."""
    if n_cycles < 1:
        raise ValueError("n_cycles must be >= 1")
    ordered = sorted(records, key=lambda r: r.order_key)
    size, extra = divmod(len(ordered), n_cycles)
    out, start = [], 0
    for i in range(n_cycles):
        end = start + size + (1 if i < extra else 0)
        out.append(ordered[start:end])
        start = end
    return out
