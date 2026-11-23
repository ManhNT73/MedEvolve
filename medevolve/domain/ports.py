"""Interfaces Module 4 reads from / writes to.

Real implementations (Neo4j/PostgreSQL) come later; `persistence/memory.py`
provides in-memory versions so modules 4–6 can be built and tested before
modules 1–3 or the databases exist.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from medevolve.domain.enums import Language, Polarity
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref

# --------------------------------------------------------------- KG views


@dataclass(frozen=True)
class LexicalTermView:
    term_id: str
    surface_norm: str
    language: Language
    term_type: str
    denotes: tuple[Ref, ...]
    evidence_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class DescriptionView:
    description_id: str
    target_ref: Ref
    language: Language
    description_type: str
    content_hash: str
    evidence_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class ClaimView:
    claim_id: str
    subject_ref: Ref
    predicate: str
    object_ref: Ref
    polarity: Polarity
    qualifiers_hash: str
    evidence_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class LocalConceptView:
    local_concept_id: str
    label_norm: str
    language: Language
    status: str


class KGSnapshotReader(Protocol):
    """Read-only view of the KG at ONE fixed revision (§16.4: fix one snapshot per batch)."""

    @property
    def revision(self) -> int: ...

    @property
    def mesh_snapshot_id(self) -> str: ...

    def concept_exists(self, ref: Ref) -> bool: ...

    def official_term_exists(self, mesh_ref: Ref, surface_norm: str, language: Language) -> bool: ...

    def find_lexical_terms(self, surface_norm: str, language: Language) -> Sequence[LexicalTermView]: ...

    def find_descriptions(self, target_ref: Ref, language: Language) -> Sequence[DescriptionView]: ...

    def find_claims(self, subject_ref: Ref, predicate: str, object_ref: Ref) -> Sequence[ClaimView]: ...

    def find_local_concepts_by_label(self, label_norm: str, language: Language) -> Sequence[LocalConceptView]: ...


# ----------------------------------------------------------- proposal ledger


class ProposalLedger(Protocol):
    """Durable record of every proposal, including rejected/pending ones (§1.2)."""

    def get_by_idempotency_key(self, idempotency_key: str) -> UpdateProposal | None: ...

    def find_by_decision_key(self, decision_key: str) -> list[UpdateProposal]: ...

    def find_open_by_dedup_key(self, dedup_key: str) -> UpdateProposal | None: ...

    def find_by_subject(self, subject_ref: Ref) -> list[UpdateProposal]: ...

    def upsert(self, proposal: UpdateProposal) -> tuple[UpdateProposal, bool]:
        """Insert unless the idempotency key exists. Returns (stored, created)."""
        ...


class Outbox(Protocol):
    def enqueue(self, event_type: str, aggregate_id: str, payload: dict) -> bool:
        """Returns False if an event with the same id was already enqueued."""
        ...
