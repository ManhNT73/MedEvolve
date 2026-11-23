"""MeSH update by release (§9.4, §14.5, E2E-06) — the only path that writes official MeSH nodes.

1. The new snapshot is already loaded and pinned (`MeshSnapshot`, source digest, §2.1).
2. It is compared with the projection in the graph: records removed, deactivated, terms changed,
   tree numbers changed, added.
3. The change is committed as its own import revision (`UpdateKind.MESH_IMPORT`, role
   `mesh_sync_service`), never through the proposal/evidence flow.
4–5. Local records that reference a changed record (DENOTES, CANDIDATE_MATCH, DESCRIBES, claim
   endpoints) are flagged for review; nothing is remapped to the "nearest" concept.
6. Removed records become OBSOLETE (not deleted) and the revision history keeps the old
   projection, so experiments on the previous snapshot stay reproducible (`snapshot(revision)`).

`mesh.snapshot.updated` lists the affected local records for alignment revalidation (Module 3,
`medevolve.alignment.revalidation`). Proposals decided on the old snapshot get 409 on apply.
"""

from __future__ import annotations

from typing import Any

from medevolve.domain.enums import ActorRole
from medevolve.domain.evolution import (
    MESH_SNAPSHOT_UPDATED,
    VISIBLE_STATUSES,
    EdgeKey,
    EdgeType,
    MeshSnapshotUpdated,
    NodeKey,
    NodeLabel,
    PatchOp,
    RecordStatus,
    UpdateApplied,
    UpdateEvent,
    UpdateKind,
)
from medevolve.domain.hashing import event_id_for, evolution_id_for, stable_hash
from medevolve.domain.ports import Outbox, UpdateEventRepository
from medevolve.domain.refs import concept_ref_from_uri
from medevolve.evolution.config import EvolutionPolicyConfig
from medevolve.evolution.patch_builder import inverse_patch
from medevolve.mesh.snapshot import MeshSnapshot
from medevolve.persistence.graph_memory import InMemoryGraphStore, mesh_term_id
from medevolve.validation.transitions import Clock, utc_now

ACTIVE = RecordStatus.ACTIVE.value
OBSOLETE = RecordStatus.OBSOLETE.value
_LOCAL_REFERENCES = (
    EdgeType.DENOTES,
    EdgeType.CANDIDATE_MATCH,
    EdgeType.DESCRIBES,
    EdgeType.ABOUT_SUBJECT,
    EdgeType.ABOUT_OBJECT,
)
# Changes that invalidate a mapping vs. ones that only call for a re-check.
_INVALIDATING = ("removed", "deactivated")


class MeshSyncService:
    def __init__(
        self,
        *,
        graph: InMemoryGraphStore,
        events: UpdateEventRepository,
        outbox: Outbox,
        config: EvolutionPolicyConfig | None = None,
        clock: Clock = utc_now,
    ):
        self.graph = graph
        self.events = events
        self.outbox = outbox
        self.config = config or EvolutionPolicyConfig()
        self.clock = clock

    def diff(self, new: MeshSnapshot) -> dict[str, list[str]]:
        """What the new release changes relative to the projection in the graph (§9.4 step 2)."""
        state = self.graph.state
        out: dict[str, list[str]] = {k: [] for k in ("removed", "deactivated", "terms_changed", "tree_changed", "added")}
        current = {key.id: props for key, props in state.iter_nodes(NodeLabel.MESH_RECORD)
                   if props.get("record_status") == ACTIVE}
        new_ids = {concept_ref_from_uri(r.uri).id: r for r in new.records()}
        for mesh_id, props in current.items():
            record = new_ids.get(mesh_id)
            if record is None:
                out["removed"].append(mesh_id)
                continue
            if props.get("active", True) and not record.active:
                out["deactivated"].append(mesh_id)
            if self._terms_in_graph(mesh_id) != self._terms_of(record):
                out["terms_changed"].append(mesh_id)
            if "tree_numbers" in props and list(props["tree_numbers"]) != list(record.tree_numbers):
                out["tree_changed"].append(mesh_id)
        out["added"] = [m for m in new_ids if m not in current]
        return {k: sorted(v) for k, v in out.items()}

    def import_snapshot(self, new: MeshSnapshot, *, actor_id: str, role: ActorRole) -> UpdateEvent | None:
        """Returns the import update event, or the stored one if this release was already imported."""
        if role is not ActorRole.MESH_SYNC_SERVICE:
            raise PermissionError(f"role {role} may not replace the MeSH snapshot (§12.4 mesh_sync_service)")
        digest = new.manifest.source_digest
        update_event_id = evolution_id_for("mesh-import", new.snapshot_id, digest)
        stored = self.events.get(update_event_id)
        if stored is not None:
            return stored
        if self.graph.mesh_snapshot_id == new.snapshot_id:
            return None
        previous = self.graph.mesh_snapshot_id
        diff = self.diff(new)
        ops = self._official_ops(new, diff)
        flagged_ops, affected = self._flag_local(diff, update_event_id, new.snapshot_id)
        commit, _ = self.graph.commit(
            update_event_id, ops + flagged_ops, kind=UpdateKind.MESH_IMPORT, expected_revision=self.graph.revision,
            mesh_snapshot_id=new.snapshot_id, allow_official=True, committed_at=self.clock().isoformat(),
        )
        event = UpdateEvent(
            update_event_id=update_event_id,
            kind=UpdateKind.MESH_IMPORT,
            action="MESH_IMPORT",
            graph_revision_before=commit.revision_before,
            graph_revision_after=commit.revision_after,
            patch=list(commit.ops),
            inverse_patch=inverse_patch(commit.ops),
            applied_by=actor_id,
            actor_role=role,
            idempotency_key=stable_hash(["mesh-import", new.snapshot_id, digest]),
            mesh_snapshot_id=new.snapshot_id,
            reason=f"MeSH import {previous} -> {new.snapshot_id} ({new.manifest.release_identifier or 'no release id'})",
            writer_version=self.config.writer_version,
            policy_version=self.config.policy_version,
            applied_at=commit.committed_at or self.clock().isoformat(),
        )
        event, _ = self.events.save(event)
        applied = UpdateApplied.from_event(event)
        self.outbox.enqueue(applied.event_type, event.update_event_id, applied.model_dump(mode="json"))
        changed = sorted({m for kind, ids in diff.items() if kind != "added" for m in ids})
        msg = MeshSnapshotUpdated(
            event_id=event_id_for(MESH_SNAPSHOT_UPDATED, update_event_id),
            update_event_id=update_event_id,
            previous_mesh_snapshot_id=previous,
            mesh_snapshot_id=new.snapshot_id,
            source_digest=digest,
            graph_revision_after=commit.revision_after,
            diff_counts={k: len(v) for k, v in diff.items()},
            changed_mesh_ids=changed,
            affected_local_refs=affected,
        )
        self.outbox.enqueue(msg.event_type, update_event_id, msg.model_dump(mode="json"))
        return event

    # -------------------------------------------------------------- internals

    def _terms_in_graph(self, mesh_id: str) -> set[tuple[str, str]]:
        state = self.graph.state
        out = set()
        for ekey, props in state.iter_edges(types=[EdgeType.HAS_TERM], source=NodeKey(label=NodeLabel.MESH_RECORD, id=mesh_id)):
            term = state.node(ekey.target) or {}
            if props.get("record_status") == ACTIVE and term.get("record_status") == ACTIVE:
                out.add((term["label"], term["lang"]))
        return out

    @staticmethod
    def _terms_of(record: Any) -> set[tuple[str, str]]:
        return {(t.label, t.lang) for c in record.concepts for t in c.terms}

    def _official_ops(self, new: MeshSnapshot, diff: dict[str, list[str]]) -> list[PatchOp]:
        state = self.graph.state
        ops: list[PatchOp] = []
        for record in sorted(new.records(), key=lambda r: r.mesh_id):
            mesh_id = concept_ref_from_uri(record.uri).id
            key = NodeKey(label=NodeLabel.MESH_RECORD, id=mesh_id)
            props = {
                "mesh_uri": record.uri, "mesh_snapshot_id": new.snapshot_id, "active": record.active,
                "record_type": record.record_type.value, "preferred_label": record.preferred_label,
                "tree_numbers": list(record.tree_numbers), "origin": "NLM", "record_status": ACTIVE,
            }
            ops.append(PatchOp(op="SET_NODE_PROPS" if state.node(key) else "CREATE_NODE", node=key, props=props))
            wanted = self._terms_of(record)
            for label, lang in sorted(wanted):
                tkey = NodeKey(label=NodeLabel.MESH_TERM, id=mesh_term_id(mesh_id, label, lang))
                tprops = {"label": label, "lang": lang, "mesh_snapshot_id": new.snapshot_id, "origin": "NLM",
                          "record_status": ACTIVE}
                ops.append(PatchOp(op="SET_NODE_PROPS" if state.node(tkey) else "CREATE_NODE", node=tkey, props=tprops))
                ops.append(PatchOp(op="UPSERT_EDGE", edge=EdgeKey(type=EdgeType.HAS_TERM, source=key, target=tkey),
                                   props={"origin": "NLM", "record_status": ACTIVE}))
            for ekey, eprops in state.iter_edges(types=[EdgeType.HAS_TERM], source=key):
                term = state.node(ekey.target) or {}
                if (term.get("label"), term.get("lang")) not in wanted and eprops.get("record_status") == ACTIVE:
                    ops.append(PatchOp(op="SET_EDGE_PROPS", edge=ekey, props={"record_status": OBSOLETE}))
                    ops.append(PatchOp(op="SET_NODE_PROPS", node=ekey.target, props={"record_status": OBSOLETE}))
        for mesh_id in diff["removed"]:
            ops.append(PatchOp(op="SET_NODE_PROPS", node=NodeKey(label=NodeLabel.MESH_RECORD, id=mesh_id),
                               props={"record_status": OBSOLETE, "obsoleted_in_snapshot": new.snapshot_id}))
        return ops

    def _flag_local(self, diff: dict[str, list[str]], update_event_id: str, snapshot_id: str) -> tuple[list[PatchOp], list[str]]:
        state = self.graph.state
        ops: list[PatchOp] = []
        affected: set[str] = set()
        seen: set[Any] = set()
        # Most severe change first: an edge is flagged once, with its strongest reason.
        for kind in ("removed", "deactivated", "terms_changed", "tree_changed"):
            for mesh_id in diff[kind]:
                target = NodeKey(label=NodeLabel.MESH_RECORD, id=mesh_id)
                for ekey, eprops in state.iter_edges(types=_LOCAL_REFERENCES, target=target):
                    if eprops.get("record_status") not in VISIBLE_STATUSES or ekey.key() in seen:
                        continue
                    seen.add(ekey.key())
                    props: dict[str, Any] = {
                        "mapping_review_status": "NEEDS_REVIEW",
                        "mapping_review_reason": f"MESH_{kind.upper()}",
                        "mapping_review_snapshot": snapshot_id,
                        "flagged_by_update_event_id": update_event_id,
                    }
                    if kind in _INVALIDATING:
                        props["record_status"] = RecordStatus.NEEDS_REVALIDATION.value
                    ops.append(PatchOp(op="SET_EDGE_PROPS", edge=ekey, props=props))
                    affected.add(f"{ekey.source.label.value}:{ekey.source.id}")
        return ops, sorted(affected)
