"""Statement view of the graph (paper §2): G_t = M ∪ H_t, provenance included in statement identity.

The property graph is the storage form; the paper reasons about *statements*. A statement is
(subject, predicate, object, provenance):

* official layer M — every active MeSH record (`rdf:type`) and official edge (HAS_TERM,
  OFFICIAL_BROADER_THAN), provenance `MESH:<snapshot id>`;
* local layer H_t — every visible local content node (`rdf:type`: LocalConcept, LexicalTerm,
  Description, MedicalClaim) and every visible local edge between content nodes (DENOTES, DESCRIBES,
  ABOUT_*, CONCEPT_RELATION, CANDIDATE_MATCH, SUPERSEDED_BY, POTENTIALLY_*), once per evidence anchor
  (`EVIDENCE:<evidence id>`; seed fixture data: `SEED`).

Because provenance is part of the identity, M and H_t are disjoint by construction, and attaching
a new anchor to existing content is a new statement (Δ⁺), not an edit.

"Removal" (Δ⁻) means the statement left the *active* layer: the record was retired (MERGED,
ROLLED_BACK, RETRACTED_BY_SOURCE, ...). Nothing is deleted; the history keeps it (§9.2 rule 6).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from medevolve.domain.evolution import (
    OFFICIAL_EDGES,
    OFFICIAL_LABELS,
    PROVENANCE_LABELS,
    VISIBLE_STATUSES,
    NodeLabel,
)
from medevolve.persistence.graph_memory import GraphState, official_cached

Layer = Literal["M", "H"]
_VISIBLE = {s.value for s in VISIBLE_STATUSES}
_OFFICIAL_EDGE_TYPES = {e.value for e in OFFICIAL_EDGES}
# Edge properties that are part of what the edge *says* (not bookkeeping).
_QUALIFYING_PROPS = ("relation", "mapping_type")


@dataclass(frozen=True, order=True, slots=True)  # ~2M official statements with SCRs
class Statement:
    layer: Layer
    subject: str
    predicate: str
    object: str
    provenance: str

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return f"[{self.layer}] {self.subject} {self.predicate} {self.object} @{self.provenance}"


def _node_id(key: tuple[str, str]) -> str:
    return f"{key[0]}:{key[1]}"


def _provenance(evidence_ids: list[str] | None, seeded: bool) -> list[str]:
    if evidence_ids:
        return [f"EVIDENCE:{e}" for e in sorted(set(evidence_ids))]
    return ["SEED"] if seeded else ["UNSOURCED"]


def official_statements(state: GraphState) -> frozenset[Statement]:
    """M: computed once per official layer (its entries are read-only; a MeSH import replaces them)."""
    return official_cached(state, "official_statements", lambda: _official_statements(state))


def _official_statements(state: GraphState) -> frozenset[Statement]:
    out: set[Statement] = set()
    for (label, nid), props in state.nodes.official.items():
        if NodeLabel(label) not in OFFICIAL_LABELS:
            continue
        if props.get("record_status") != "ACTIVE" or props.get("active", True) is False:
            continue
        out.add(Statement("M", _node_id((label, nid)), "rdf:type", label,
                          f"MESH:{props.get('mesh_snapshot_id', state.mesh_snapshot_id)}"))
    for (etype, src, tgt), props in state.edges.official.items():
        if etype not in _OFFICIAL_EDGE_TYPES or props.get("record_status") != "ACTIVE":
            continue
        snapshot = (state.nodes.get(src) or {}).get("mesh_snapshot_id", state.mesh_snapshot_id)
        out.add(Statement("M", _node_id(src), etype, _node_id(tgt), f"MESH:{snapshot}"))
    return frozenset(out)


def local_statements(state: GraphState) -> frozenset[Statement]:
    out: set[Statement] = set()
    for (label, nid), props in state.nodes.local.items():
        node_label = NodeLabel(label)
        if node_label in OFFICIAL_LABELS or node_label in PROVENANCE_LABELS:
            continue
        if props.get("record_status", "ACTIVE") not in _VISIBLE:
            continue
        for prov in _provenance(props.get("evidence_ids"), bool(props.get("seeded"))):
            out.add(Statement("H", _node_id((label, nid)), "rdf:type", label, prov))
    for (etype, src, tgt), props in state.edges.local.items():
        if etype in _OFFICIAL_EDGE_TYPES:
            continue
        if NodeLabel(src[0]) in PROVENANCE_LABELS or NodeLabel(tgt[0]) in PROVENANCE_LABELS:
            continue  # evidence links and provenance chains are the provenance, not statements
        if props.get("record_status", "ACTIVE") not in _VISIBLE:
            continue
        qualifier = next((str(props[k]) for k in _QUALIFYING_PROPS if props.get(k)), None)
        predicate = f"{etype}:{qualifier}" if qualifier else etype
        source_props = state.nodes.get(src) or {}
        evidence = props.get("evidence_ids") or source_props.get("evidence_ids")
        seeded = bool(props.get("seeded") or source_props.get("seeded"))
        for prov in _provenance(evidence, seeded):
            out.add(Statement("H", _node_id(src), predicate, _node_id(tgt), prov))
    return frozenset(out)


@dataclass(frozen=True)
class StatementDelta:
    """Δ⁺ / Δ⁻ of one accepted action (paper Eq. 2): H^(j) = (H^(j-1) \\ Δ⁻) ∪ Δ⁺."""

    added: frozenset[Statement]
    removed: frozenset[Statement]

    @property
    def disjoint(self) -> bool:
        return not (self.added & self.removed)

    @property
    def local_only(self) -> bool:
        return all(s.layer == "H" for s in self.added | self.removed)

    def summary(self) -> dict[str, int]:
        return {"added": len(self.added), "removed": len(self.removed)}


def statement_delta(before: frozenset[Statement], after: frozenset[Statement]) -> StatementDelta:
    return StatementDelta(added=after - before, removed=before - after)
