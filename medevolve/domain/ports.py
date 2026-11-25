"""Interfaces modules 4–6 read from / write to.

Real implementations (Neo4j/PostgreSQL) come later; `persistence/memory.py`
provides in-memory versions so modules 4–6 can be built and tested before
modules 1–3 or the databases exist.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from medevolve.domain.enums import Language, Polarity, ProposalStatus, UpdateAction
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref

if TYPE_CHECKING:
    from medevolve.alignment.records import AlignmentRunRecord
    from medevolve.domain.evolution import UpdateEvent, UpdateKind
    from medevolve.domain.schemas import AlignmentResult, ExtractionResult
    from medevolve.domain.validation import AuditEntry, ReviewTask, ValidationResult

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
    modality: str = "ASSERTED"
    # Language of the source statement (None for seeded claims that do not state it).
    language: Language | None = None


@dataclass(frozen=True)
class LocalConceptView:
    local_concept_id: str
    label_norm: str
    language: Language
    status: str
    preferred_label: str | None = None
    entity_type: str | None = None


@dataclass(frozen=True)
class InformationObjectView:
    """An information object of the local layer (local-layer-design.md §2): alias (lexical term),
    description or claim, with its language and the concepts it refers to."""

    ref: Ref
    kind: Literal["ALIAS", "DESCRIPTION", "CLAIM"]
    language: Language | None
    concept_refs: tuple[Ref, ...]


@dataclass(frozen=True)
class ConceptRelationView:
    """Accepted typed relation `source -[relation]-> target` between two distinct concepts (paper §2)."""

    source_ref: Ref
    relation: str
    target_ref: Ref
    evidence_ids: frozenset[str] = field(default_factory=frozenset)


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

    def entity_exists(self, ref: Ref) -> bool:
        """Any graph entity (concept, lexical term, description, claim) at this revision. Used by Module 5."""
        ...

    def resolve_concept(self, ref: Ref) -> Ref | None:
        """The active concept `ref` stands for: itself if it exists, else the survivor its MERGE
        redirects lead to (paper §2: retired identifiers resolve through Merge redirects); None if
        neither exists."""
        ...

    def find_concept_relations(self, source_ref: Ref) -> Sequence[ConceptRelationView]:
        """Accepted typed relations (LINK_RELATION) whose source is `source_ref`."""
        ...

    def get_local_concept(self, ref: Ref) -> LocalConceptView | None:
        """The local concept `ref` stands for (through MERGE redirects); None for MeSH or unknown refs.
        Its `language` is what the language scope (VI–VI / ZH–ZH) is checked against."""
        ...

    def information_object(self, ref: Ref) -> InformationObjectView | None:
        """An alias (lexical term), description or claim of the local layer; None otherwise."""
        ...


class AlignmentKGReader(KGSnapshotReader, Protocol):
    """What Module 3 additionally needs: enumerate the accepted local layer to index it once per batch."""

    def all_lexical_terms(self) -> Sequence[LexicalTermView]: ...

    def all_local_concepts(self) -> Sequence[LocalConceptView]: ...


class AlignmentRepository(Protocol):
    """`alignment_runs` + `mapping_candidates` (§10.5). Runs are immutable; UNIQUE(alignment_key)."""

    def get(self, alignment_run_id: str) -> AlignmentRunRecord | None: ...

    def get_by_key(self, alignment_key: str) -> AlignmentRunRecord | None: ...

    def save(self, record: AlignmentRunRecord) -> tuple[AlignmentRunRecord, bool]:
        """Insert unless the alignment key exists. Returns (stored, created)."""
        ...

    def for_extraction(self, extraction_run_id: str) -> list[AlignmentRunRecord]: ...


# ----------------------------------------------------------- proposal ledger


class ProposalLedger(Protocol):
    """Durable record of every proposal, including rejected/pending ones (§1.2)."""

    def get_by_idempotency_key(self, idempotency_key: str) -> UpdateProposal | None: ...

    def find_by_decision_key(self, decision_key: str) -> list[UpdateProposal]: ...

    def find_open_by_dedup_key(self, dedup_key: str) -> UpdateProposal | None: ...

    def find_by_subject(self, subject_ref: Ref) -> list[UpdateProposal]: ...

    def find_dependents(self, proposal_id: str) -> list[UpdateProposal]:
        """Proposals whose `depends_on` contains `proposal_id`."""
        ...

    def find_open_by_action(self, action: UpdateAction) -> list[UpdateProposal]:
        """KG-changing proposals of `action` that are still open (same statuses as dedup blocking).
        The Module 4 agent reads the pending CREATE_PROVISIONAL proposals: concepts that exist only
        as proposals are equivalence candidates too."""
        ...

    def upsert(self, proposal: UpdateProposal) -> tuple[UpdateProposal, bool]:
        """Insert unless the idempotency key exists. Returns (stored, created)."""
        ...


class ProposalStore(ProposalLedger, Protocol):
    """Ledger + the status operations Module 5 needs. Status changes are compare-and-set."""

    def get(self, proposal_id: str) -> UpdateProposal | None: ...

    def compare_and_set_status(
        self, proposal_id: str, expected: ProposalStatus, new: ProposalStatus
    ) -> UpdateProposal:
        """Raise `ConcurrentStatusChange` if the stored status is not `expected`."""
        ...

    def find_by_status(self, status: ProposalStatus) -> list[UpdateProposal]: ...

    def find_by_dedup_key(self, dedup_key: str) -> list[UpdateProposal]: ...

    def find_by_document_version(self, document_version_id: str) -> list[UpdateProposal]: ...

    def find_duplicates_of(self, proposal_id: str) -> list[UpdateProposal]:
        """NO_OP proposals whose payload.duplicate_of_proposal_id is `proposal_id`."""
        ...


class Outbox(Protocol):
    def enqueue(self, event_type: str, aggregate_id: str, payload: dict) -> bool:
        """Returns False if an event with the same id was already enqueued."""
        ...


# -------------------------------------------------- upstream records (Module 5)

VersionStatus = Literal["CURRENT", "SUPERSEDED", "SOURCE_REMOVED", "RETRACTED"]


@dataclass(frozen=True)
class DocumentTextView:
    """Module 1 normalized document text of one version. Module 2 2.0 evidence offsets are Unicode
    code points into `text` (document-absolute, `offset_origin=normalized_document`)."""

    document_version_id: str
    text: str
    text_hash: str


@dataclass(frozen=True)
class DocumentVersionView:
    document_version_id: str
    document_id: str
    source_id: str
    language: str
    status: VersionStatus
    superseded_by: str | None = None


@dataclass(frozen=True)
class SourceView:
    source_id: str
    trust_tier: str
    approved: bool
    enabled: bool
    allow_store: bool
    license_policy: str | None = None
    # Sources copying the same origin share a cluster (§15.2). None = independence unknown.
    source_cluster_id: str | None = None


class UpstreamRecords(Protocol):
    """Read-only access to what modules 1–3 persisted (PostgreSQL in production)."""

    def get_extraction(self, extraction_run_id: str) -> ExtractionResult | None: ...

    def get_alignment(self, alignment_run_id: str) -> AlignmentResult | None: ...

    def get_document_text(self, document_version_id: str) -> DocumentTextView | None: ...

    def get_document_version(self, document_version_id: str) -> DocumentVersionView | None: ...

    def get_source(self, source_id: str) -> SourceView | None: ...


# ----------------------------------------------------- Module 5 repositories


class ValidationRepository(Protocol):
    """`validation_runs` (§10.5). Results are immutable; a revalidation is a new run."""

    def get(self, validation_run_id: str) -> ValidationResult | None: ...

    def get_by_key(self, validation_key: str) -> ValidationResult | None: ...

    def save(self, result: ValidationResult) -> tuple[ValidationResult, bool]: ...

    def latest_for(self, proposal_id: str) -> ValidationResult | None: ...

    def for_proposal(self, proposal_id: str) -> list[ValidationResult]: ...


class ReviewRepository(Protocol):
    """`review_tasks` (§10.5)."""

    def get(self, review_task_id: str) -> ReviewTask | None: ...

    def add(self, task: ReviewTask) -> tuple[ReviewTask, bool]: ...

    def replace(self, task: ReviewTask) -> None: ...

    def for_proposal(self, proposal_id: str) -> list[ReviewTask]: ...

    def open_tasks(self) -> list[ReviewTask]: ...


class AuditLog(Protocol):
    def append(self, entry: AuditEntry) -> bool:
        """Append-only. Returns False if the same entry id was already recorded."""
        ...

    def for_proposal(self, proposal_id: str) -> list[AuditEntry]: ...


class ProcessedEvents(Protocol):
    """Consumer-side dedup for at-least-once delivery (§13.2). Mark only after the work is durable."""

    def is_processed(self, consumer: str, event_id: str) -> bool: ...

    def mark_processed(self, consumer: str, event_id: str) -> bool:
        """True the first time this consumer sees the event."""
        ...


# ----------------------------------------------------- Module 6 repositories


class UpdateEventRepository(Protocol):
    """`update_events` (§9.3, §10.6): append-only. UNIQUE(update_event_id); one APPLY per proposal."""

    def get(self, update_event_id: str) -> UpdateEvent | None: ...

    def save(self, event: UpdateEvent) -> tuple[UpdateEvent, bool]:
        """Insert unless the id (or an APPLY of the same proposal) exists. Returns (stored, created)."""
        ...

    def apply_event_for(self, proposal_id: str) -> UpdateEvent | None: ...

    def for_proposal(self, proposal_id: str) -> list[UpdateEvent]: ...

    def of_kind(self, kind: UpdateKind) -> list[UpdateEvent]: ...

    def all(self) -> list[UpdateEvent]: ...
