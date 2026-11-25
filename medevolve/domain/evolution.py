"""Module 6 contracts: graph patches, update events (§9.3), `UpdateApplied` (§11.6) and apply outcomes (§12.3).

A patch is a list of primitive, deterministic graph operations. The writer resolves
each op against the graph when it commits (recording the values it overwrote), so
every committed patch has an exact inverse (§9.2 rule 6). Nothing is ever deleted:
the inverse of a creation retires the record (`record_status=ROLLED_BACK`).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import Field

from medevolve.domain.enums import ActorRole, TemporalStatus
from medevolve.domain.hashing import event_id_for
from medevolve.domain.refs import Ref
from medevolve.domain.schemas import SCHEMA_VERSION, SHA256_PATTERN, ContractModel

# ------------------------------------------------------------------ graph vocabulary (§10.2, §10.3)


class NodeLabel(StrEnum):
    MESH_RECORD = "MeSHRecord"
    MESH_TERM = "MeSHTerm"
    LOCAL_CONCEPT = "LocalConcept"
    LEXICAL_TERM = "LexicalTerm"
    DESCRIPTION = "Description"
    MEDICAL_CLAIM = "MedicalClaim"
    EVIDENCE = "Evidence"
    DOCUMENT_VERSION = "DocumentVersion"
    SOURCE = "Source"


class EdgeType(StrEnum):
    HAS_TERM = "HAS_TERM"
    OFFICIAL_BROADER_THAN = "OFFICIAL_BROADER_THAN"
    DENOTES = "DENOTES"
    CANDIDATE_MATCH = "CANDIDATE_MATCH"
    # LINK_RELATION (paper §2): accepted typed relation between two distinct concepts, property
    # `relation` in {BROADER, NARROWER, RELATED}. Unlike CANDIDATE_MATCH it was validated.
    CONCEPT_RELATION = "CONCEPT_RELATION"
    DESCRIBES = "DESCRIBES"
    ABOUT_SUBJECT = "ABOUT_SUBJECT"
    ABOUT_OBJECT = "ABOUT_OBJECT"
    SUPPORTED_BY = "SUPPORTED_BY"
    REFUTED_BY = "REFUTED_BY"
    # Evidence that only gives context (heading, attribution): kept, but neither supports nor refutes.
    HAS_CONTEXT = "HAS_CONTEXT"
    PART_OF = "PART_OF"
    PUBLISHED_BY = "PUBLISHED_BY"
    # MERGE_LOCAL keeps a redirect from the merged concept to the survivor (§9.5).
    SUPERSEDED_BY = "SUPERSEDED_BY"
    # §14.3: claims kept separate, linked for review.
    POTENTIALLY_RELATED = "POTENTIALLY_RELATED"
    POTENTIALLY_CONFLICTING = "POTENTIALLY_CONFLICTING"


# Official NLM content: only the MeSH import/sync job may write these (§9.2 rule 1).
OFFICIAL_LABELS: frozenset[NodeLabel] = frozenset({NodeLabel.MESH_RECORD, NodeLabel.MESH_TERM})
OFFICIAL_EDGES: frozenset[EdgeType] = frozenset({EdgeType.HAS_TERM, EdgeType.OFFICIAL_BROADER_THAN})
# Provenance records describe sources; they are shared between updates, never retired by one.
PROVENANCE_LABELS: frozenset[NodeLabel] = frozenset(
    {NodeLabel.EVIDENCE, NodeLabel.DOCUMENT_VERSION, NodeLabel.SOURCE}
)
# local-layer-design.md: concept nodes (official MeSH records, local concepts) vs. the information
# objects attached to them (alias = LexicalTerm + its DENOTES edge, description, claim).
CONCEPT_LABELS: frozenset[NodeLabel] = frozenset({NodeLabel.MESH_RECORD, NodeLabel.LOCAL_CONCEPT})
INFORMATION_LABELS: frozenset[NodeLabel] = frozenset(
    {NodeLabel.LEXICAL_TERM, NodeLabel.DESCRIPTION, NodeLabel.MEDICAL_CLAIM}
)


class RecordStatus(StrEnum):
    """Validity of a local-layer record (§9.2 rule 8, §13.4). History is never deleted."""

    ACTIVE = "ACTIVE"
    # Its evidence changed at the source or a dependency was rolled back (§13.4, §14.4).
    NEEDS_REVALIDATION = "NEEDS_REVALIDATION"
    RETRACTED_BY_SOURCE = "RETRACTED_BY_SOURCE"
    # Compensating event of a wrong update (§13.4).
    ROLLED_BACK = "ROLLED_BACK"
    # MERGE_LOCAL: superseded by the survivor, kept as a redirect (§9.5).
    MERGED = "MERGED"
    DEPRECATED = "DEPRECATED"
    # MeSH sync: a record no longer in the current NLM release (§9.4). Official layer only.
    OBSOLETE = "OBSOLETE"


# Records the KG reader shows to modules 3–5. Flagged records stay visible so that nobody
# proposes a duplicate while a human looks at them; retired ones are only in history.
VISIBLE_STATUSES: frozenset[RecordStatus] = frozenset({RecordStatus.ACTIVE, RecordStatus.NEEDS_REVALIDATION})


class NodeKey(ContractModel):
    label: NodeLabel
    id: str = Field(min_length=1)

    def key(self) -> tuple[str, str]:
        return (self.label.value, self.id)


class EdgeKey(ContractModel):
    type: EdgeType
    source: NodeKey
    target: NodeKey

    def key(self) -> tuple[str, tuple[str, str], tuple[str, str]]:
        return (self.type.value, self.source.key(), self.target.key())


OpKind = Literal["CREATE_NODE", "ENSURE_NODE", "SET_NODE_PROPS", "UPSERT_EDGE", "SET_EDGE_PROPS"]


class PatchOp(ContractModel):
    """One primitive change.

    - CREATE_NODE: the node must not exist (MERGE on a normalized ID must not hide a duplicate).
    - ENSURE_NODE: create if missing, never modify (shared provenance: Evidence, DocumentVersion, Source).
    - SET_NODE_PROPS / SET_EDGE_PROPS: the record must exist; `before` is filled at commit.
    - UPSERT_EDGE: create the edge, or set the given props on the existing one (`before` filled at commit).
    """

    op: OpKind
    node: NodeKey | None = None
    edge: EdgeKey | None = None
    props: dict[str, Any] = Field(default_factory=dict)
    # Filled by the writer when the op is committed: values the op overwrote; None = record created.
    before: dict[str, Any] | None = None
    created: bool | None = None

    def target_key(self) -> Any:
        return self.node.key() if self.node is not None else self.edge.key()  # type: ignore[union-attr]


# ------------------------------------------------------------------ update events (§9.3)


class UpdateKind(StrEnum):
    # A validated proposal applied to the local layer.
    APPLY = "APPLY"
    # Compensating event that reverses an earlier APPLY (§13.4).
    COMPENSATION = "COMPENSATION"
    # Validity change after a source correction/removal (§9.5 RETRACT/DEPRECATE, §14.4).
    STATUS_CHANGE = "STATUS_CHANGE"
    # Import revision of a new NLM MeSH release (§9.4), separate from the evidence flow.
    MESH_IMPORT = "MESH_IMPORT"


class UpdateEvent(ContractModel):
    """Row of `update_events` (§10.6) with the history fields of §9.3."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    update_event_id: str
    kind: UpdateKind
    proposal_id: str | None = None
    # Proposal action for APPLY; RETRACT/DEPRECATE/COMPENSATE/MESH_IMPORT otherwise.
    action: str
    graph_revision_before: int = Field(ge=0)
    graph_revision_after: int = Field(ge=0)
    target_ref_after: Ref | None = None
    patch: list[PatchOp]
    inverse_patch: list[PatchOp]
    evidence_ids: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    document_version_ids: list[str] = Field(default_factory=list)
    # Who approved it (validator service or the human reviewer) and on which validation run.
    validated_by: str | None = None
    validation_run_id: str | None = None
    review_task_id: str | None = None
    applied_by: str
    actor_role: ActorRole
    idempotency_key: str = Field(pattern=SHA256_PATTERN)
    model_config_hash: str | None = None
    mesh_snapshot_id: str
    # [ĐỀ XUẤT] the revision the approval was validated at, when the writer proved the
    # intermediate commits disjoint from what the validation read (§13.3).
    rebased_from_revision: int | None = None
    # [ĐỀ XUẤT] NO_OP duplicates whose verified evidence was gathered on apply (Module 4 contract).
    merged_duplicate_proposal_ids: list[str] = Field(default_factory=list)
    compensates_update_event_id: str | None = None
    trigger_event_id: str | None = None
    # [ĐỀ XUẤT] paper §2: resulting graph version (t, j) — cycle t, j-th accepted action of the cycle
    # (j >= 1). Set when the apply runs inside a cycle (`orchestration.CycleRunner`).
    cycle_index: int | None = Field(default=None, ge=1)
    cycle_step: int | None = Field(default=None, ge=1)
    reason: str = ""
    writer_version: str
    policy_version: str
    applied_at: str


KG_UPDATE_APPLIED = "kg.update.applied"
# [ĐỀ XUẤT] Not in §12.1: an apply was refused because the KG moved (§13.3); Module 5 revalidates.
KG_APPLY_CONFLICT = "kg.apply.conflict"
MESH_SNAPSHOT_UPDATED = "mesh.snapshot.updated"


class UpdateApplied(ContractModel):
    """`kg.update.applied` (§11.6). Published for every committed revision; `update_kind` [ĐỀ XUẤT]
    lets consumers (Module 4 re-deciding `depends_on`, index updaters) tell applies from
    compensations, validity changes and MeSH imports."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_type: Literal["kg.update.applied"] = KG_UPDATE_APPLIED
    event_id: str
    update_event_id: str
    update_kind: UpdateKind
    proposal_id: str | None = None
    action: str
    graph_revision_before: int
    graph_revision_after: int
    target_ref_after: Ref | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    mesh_snapshot_id: str
    applied_at: str

    @classmethod
    def from_event(cls, event: UpdateEvent) -> UpdateApplied:
        return cls(
            event_id=event_id_for(KG_UPDATE_APPLIED, event.update_event_id),
            update_event_id=event.update_event_id,
            update_kind=event.kind,
            proposal_id=event.proposal_id,
            action=event.action,
            graph_revision_before=event.graph_revision_before,
            graph_revision_after=event.graph_revision_after,
            target_ref_after=event.target_ref_after,
            evidence_ids=event.evidence_ids,
            mesh_snapshot_id=event.mesh_snapshot_id,
            applied_at=event.applied_at,
        )


class ApplyConflict(ContractModel):
    """`kg.apply.conflict` [ĐỀ XUẤT]: the 409 of §12.3 as an event, so Module 5 revalidates on the
    current snapshot (`validate(..., reason="apply.409")`) instead of the writer applying blindly."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_type: Literal["kg.apply.conflict"] = KG_APPLY_CONFLICT
    event_id: str
    proposal_id: str
    validation_run_id: str
    expected_kg_revision: int
    current_kg_revision: int
    mesh_snapshot_id: str
    codes: list[str]
    # Footprint keys written by intermediate commits that the approval depended on.
    overlapping_keys: list[str] = Field(default_factory=list)


class MeshSnapshotUpdated(ContractModel):
    """`mesh.snapshot.updated` (§12.1): consumed by alignment revalidation. Lists the local mappings
    marked for review; nothing was remapped (§9.4 step 5)."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_type: Literal["mesh.snapshot.updated"] = MESH_SNAPSHOT_UPDATED
    event_id: str
    update_event_id: str
    previous_mesh_snapshot_id: str
    mesh_snapshot_id: str
    source_digest: str
    graph_revision_after: int
    diff_counts: dict[str, int]
    changed_mesh_ids: list[str]
    affected_local_refs: list[str]


# ------------------------------------------------------------------ apply outcome (§12.3)


class ApplyOutcome(StrEnum):
    APPLIED = "APPLIED"
    ALREADY_APPLIED = "ALREADY_APPLIED"
    CONFLICT = "CONFLICT"
    UNPROCESSABLE = "UNPROCESSABLE"
    FORBIDDEN = "FORBIDDEN"
    # The graph write failed; the proposal is APPLY_FAILED (retryable) or MANUAL_RECOVERY.
    FAILED = "FAILED"


HTTP_STATUS: dict[ApplyOutcome, int] = {
    ApplyOutcome.APPLIED: 200,
    ApplyOutcome.ALREADY_APPLIED: 200,
    ApplyOutcome.CONFLICT: 409,
    ApplyOutcome.UNPROCESSABLE: 422,
    ApplyOutcome.FORBIDDEN: 403,
    ApplyOutcome.FAILED: 500,
}


class ApplyResult(ContractModel):
    outcome: ApplyOutcome
    proposal_id: str
    codes: list[str] = Field(default_factory=list)
    update_event: UpdateEvent | None = None
    current_kg_revision: int
    detail: dict[str, Any] = Field(default_factory=dict)

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.outcome]

    @property
    def terminal(self) -> bool:
        """Safe to ACK the triggering event: retrying the same request would give the same answer."""
        return self.outcome is not ApplyOutcome.FAILED


class RevalidationMark(ContractModel):
    """What `kg.revalidation.requested` did to the graph (§14.4)."""

    proposal_id: str
    temporal_status: TemporalStatus
    update_event: UpdateEvent | None = None
    deferred: bool = False
    codes: list[str] = Field(default_factory=list)
