"""Read side of Module 6 (§12.2 `GET /v1/concepts/{id}`, `/v1/claims/{id}/evidence`,
`/v1/kg/revisions/{id}`, `/v1/update-events`). Plain functions over the graph and the event log,
ready to be wrapped by an HTTP layer. Every answer can be asked at a past revision (E2E-05)."""

from __future__ import annotations

from typing import Any

from medevolve.domain.enums import RefKind
from medevolve.domain.evolution import EdgeType, NodeKey, NodeLabel, UpdateEvent, UpdateKind
from medevolve.domain.ports import UpdateEventRepository
from medevolve.domain.refs import Ref, concept_ref_from_uri
from medevolve.persistence.graph_memory import GraphState, InMemoryGraphStore, node_key_for

_EVIDENCE_EDGES = (EdgeType.SUPPORTED_BY, EdgeType.REFUTED_BY, EdgeType.HAS_CONTEXT)


class GraphQueries:
    def __init__(self, graph: InMemoryGraphStore, events: UpdateEventRepository):
        self.graph = graph
        self.events = events

    def _state(self, revision: int | None) -> GraphState:
        return self.graph.state if revision is None else self.graph.state_at(revision)

    def concept(self, concept_id: str, *, revision: int | None = None) -> dict[str, Any] | None:
        """An official or local concept with what the local layer says about it (all statuses shown)."""
        ref = concept_ref_from_uri(concept_id)
        state = self._state(revision)
        key = node_key_for(ref)
        props = state.node(key)
        if props is None:
            return None
        official_terms = []
        for ekey, _ in state.iter_edges(types=[EdgeType.HAS_TERM], source=key):
            t = state.node(ekey.target) or {}
            official_terms.append({"label": t.get("label"), "lang": t.get("lang"), "record_status": t.get("record_status")})

        def incoming(etype: EdgeType) -> list[dict[str, Any]]:
            return [
                {"id": e.source.id, "edge": dict(eprops), "node": dict(state.node(e.source) or {})}
                for e, eprops in state.iter_edges(types=[etype], target=key)
            ]

        return {
            "ref": ref.model_dump(mode="json"),
            "official": ref.kind is RefKind.MESH_RECORD,
            "revision": state.revision,
            "mesh_snapshot_id": state.mesh_snapshot_id,
            "properties": dict(props),
            "official_terms": sorted(official_terms, key=lambda t: (t["lang"] or "", t["label"] or "")),
            "local_terms": incoming(EdgeType.DENOTES),
            "descriptions": incoming(EdgeType.DESCRIBES),
            "claims_as_subject": incoming(EdgeType.ABOUT_SUBJECT),
            "claims_as_object": incoming(EdgeType.ABOUT_OBJECT),
            "candidate_matches": [
                {"target": e.target.id, "edge": dict(eprops)}
                for e, eprops in state.iter_edges(types=[EdgeType.CANDIDATE_MATCH], source=key)
            ],
        }

    def evidence_of(self, ref: Ref, *, revision: int | None = None) -> list[dict[str, Any]]:
        """Entity -> Evidence -> DocumentVersion -> Source (§10.3 provenance chain)."""
        state = self._state(revision)
        out = []
        for ekey, eprops in state.iter_edges(types=_EVIDENCE_EDGES, source=node_key_for(ref)):
            evidence = state.node(ekey.target) or {}
            dv_key = NodeKey(label=NodeLabel.DOCUMENT_VERSION, id=evidence.get("document_version_id", ""))
            version = state.node(dv_key) or {}
            source = state.node(NodeKey(label=NodeLabel.SOURCE, id=version.get("source_id", ""))) or {}
            out.append({
                "relation": ekey.type.value,
                "link_status": eprops.get("record_status"),
                "proposal_id": eprops.get("proposal_id"),
                "evidence": dict(evidence),
                "document_version": dict(version),
                "source": dict(source),
            })
        return sorted(out, key=lambda r: r["evidence"].get("evidence_id", ""))

    def claim_evidence(self, claim_id: str, *, revision: int | None = None) -> list[dict[str, Any]]:
        return self.evidence_of(Ref(kind=RefKind.MEDICAL_CLAIM, id=claim_id), revision=revision)

    def revision(self, revision: int) -> dict[str, Any] | None:
        """`kg_revisions` row: which update produced this revision."""
        commit = next((c for c in self.graph.commits() if c.revision_after == revision), None)
        if commit is None:
            return None
        return {
            "revision_id": commit.revision_after,
            "parent_revision": commit.revision_before,
            "update_event_id": commit.update_event_id,
            "kind": commit.kind.value,
            "proposal_id": commit.proposal_id,
            "mesh_snapshot_id": commit.mesh_snapshot_id,
            "applied_at": commit.committed_at,
            "op_count": len(commit.ops),
        }

    def update_events(self, *, proposal_id: str | None = None, kind: UpdateKind | None = None) -> list[UpdateEvent]:
        events = self.events.for_proposal(proposal_id) if proposal_id else self.events.all()
        return [e for e in events if kind is None or e.kind is kind]
