"""Graph invariants checked after every accepted action (paper §2 "Results": MeSH immutability,
anchor validity and redirect consistency; plus M ∩ H = ∅).

A violation is an implementation failure, not a judgement error of extraction/alignment/validation:
the checks only read the projection and the upstream records.

* MESH_MUTATED — the official statement set differs from the pinned baseline (only the MeSH sync job,
  a separate MESH_IMPORT revision, may change it; refresh the baseline after an import).
* LAYER_OVERLAP — a local record carries an official label/edge, a MeSH record is not NLM-origin, or a
  local record is missing `origin=MEDEVOLVE`.
* ANCHOR_INVALID — an evidence anchor (x, b, e) of an active local record is not a valid span of its
  document version: missing text, 0 <= b < e <= L_x violated, or the quote hash no longer matches.
* REDIRECT_INCONSISTENT — a retired (MERGED) local concept has no single redirect to a live concept,
  a redirect chain loops, or active content still references a retired concept.
* LANGUAGE_SCOPE_VIOLATED — an active local edge crosses the language scope (local-layer-design.md §4):
  an alias/description/claim attached to a local concept of another language, or a relation, candidate
  match or merge redirect between local concepts of different languages.

`check_graph_invariants` checks the whole graph; `IncrementalInvariantChecker` gives the same answer
after one step by re-checking only what the step wrote (both use the per-entry checks below).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.evolution import (
    OFFICIAL_EDGES,
    OFFICIAL_LABELS,
    PROVENANCE_LABELS,
    VISIBLE_STATUSES,
    EdgeType,
    NodeKey,
    NodeLabel,
    PatchOp,
    RecordStatus,
)
from medevolve.domain.hashing import sha256_hex
from medevolve.domain.ports import UpstreamRecords
from medevolve.evolution.statements import Statement, official_statements, touched_keys
from medevolve.persistence.graph_memory import GraphState, official_cached

_VISIBLE = {s.value for s in VISIBLE_STATUSES}
_OFFICIAL_EDGE_TYPES = {e.value for e in OFFICIAL_EDGES}
_REFERENCING = {EdgeType.DENOTES.value, EdgeType.DESCRIBES.value, EdgeType.ABOUT_SUBJECT.value,
                EdgeType.ABOUT_OBJECT.value, EdgeType.CONCEPT_RELATION.value}


@dataclass(frozen=True)
class InvariantViolation:
    code: str
    ref: str
    detail: dict[str, Any] = field(default_factory=dict)


class GraphInvariantError(RuntimeError):
    def __init__(self, violations: list[InvariantViolation], where: str = ""):
        super().__init__(f"{len(violations)} graph invariant violation(s){' after ' + where if where else ''}: "
                         + "; ".join(f"{v.code} {v.ref}" for v in violations[:5]))
        self.violations = violations


def check_mesh_immutability(state: GraphState, baseline: frozenset[Statement]) -> list[InvariantViolation]:
    current = official_statements(state)
    if current is baseline or current == baseline:  # same official layer -> the same cached set
        return []
    return [InvariantViolation("MESH_MUTATED", "official-layer", {
        "added": sorted(str(s) for s in current - baseline)[:20],
        "removed": sorted(str(s) for s in baseline - current)[:20],
    })]


# ------------------------------------------------------------------ LAYER_OVERLAP


def check_layer_disjoint(state: GraphState) -> list[InvariantViolation]:
    """Official entries are checked once per official layer (read-only between MeSH imports)."""
    return [*_official_layer_overlap(state), *_check_layer_disjoint(state, official=False)]


def _official_layer_overlap(state: GraphState) -> list[InvariantViolation]:
    return official_cached(state, "layer_overlap", lambda: _check_layer_disjoint(state, official=True))


def _layer_node_violation(key: tuple[str, str], props: dict[str, Any]) -> InvariantViolation | None:
    label, nid = key
    lbl = NodeLabel(label)
    if lbl in OFFICIAL_LABELS:
        if props.get("origin") != "NLM":
            return InvariantViolation("LAYER_OVERLAP", f"{label}:{nid}", {"origin": props.get("origin")})
    elif lbl not in PROVENANCE_LABELS and props.get("origin") != "MEDEVOLVE":
        return InvariantViolation("LAYER_OVERLAP", f"{label}:{nid}", {"origin": props.get("origin")})
    return None


def _layer_edge_violation(key: tuple[str, Any, Any], props: dict[str, Any]) -> InvariantViolation | None:
    etype, src, tgt = key
    if etype in _OFFICIAL_EDGE_TYPES:
        if props.get("origin") != "NLM":
            return InvariantViolation("LAYER_OVERLAP", f"{etype}:{src[1]}->{tgt[1]}", {"origin": props.get("origin")})
    elif NodeLabel(src[0]) in OFFICIAL_LABELS:
        # A local edge hanging off an official record would be an edit of the MeSH record.
        return InvariantViolation("LAYER_OVERLAP", f"{etype}:{src[1]}->{tgt[1]}", {"reason": "official source"})
    elif NodeLabel(src[0]) not in PROVENANCE_LABELS and props.get("origin") != "MEDEVOLVE":
        return InvariantViolation("LAYER_OVERLAP", f"{etype}:{src[1]}->{tgt[1]}", {"origin": props.get("origin")})
    return None


def _check_layer_disjoint(state: GraphState, *, official: bool) -> list[InvariantViolation]:
    nodes = state.nodes.official if official else state.nodes.local
    edges = state.edges.official if official else state.edges.local
    out = [v for key, props in nodes.items() if (v := _layer_node_violation(key, props)) is not None]
    out += [v for key, props in edges.items() if (v := _layer_edge_violation(key, props)) is not None]
    return out


# ------------------------------------------------------------------ ANCHOR_INVALID


def _cited_evidence(key: tuple[str, str], props: dict[str, Any]) -> set[str]:
    """Evidence anchors an active, non-seeded local content record rests on."""
    label = NodeLabel(key[0])
    if label in OFFICIAL_LABELS or label in PROVENANCE_LABELS or props.get("seeded"):
        return set()
    if props.get("record_status", "ACTIVE") not in _VISIBLE:
        return set()
    return set(props.get("evidence_ids", []))


def _anchor_violations(state: GraphState, upstream: UpstreamRecords, cited: set[str]) -> list[InvariantViolation]:
    out = []
    for evidence_id in sorted(cited):
        ev = state.node(NodeKey(label=NodeLabel.EVIDENCE, id=evidence_id))
        if ev is None:
            out.append(InvariantViolation("ANCHOR_INVALID", evidence_id, {"reason": "no Evidence node"}))
            continue
        text = upstream.get_document_text(ev["document_version_id"])
        b, e = ev.get("start_char"), ev.get("end_char")
        if text is None:
            out.append(InvariantViolation("ANCHOR_INVALID", evidence_id, {"reason": "document text missing"}))
        elif not (isinstance(b, int) and isinstance(e, int) and 0 <= b < e <= len(text.text)):
            out.append(InvariantViolation("ANCHOR_INVALID", evidence_id, {"reason": "offsets", "span": [b, e],
                                                                         "length": len(text.text)}))
        elif sha256_hex(text.text[b:e]) != ev.get("quote_hash"):
            out.append(InvariantViolation("ANCHOR_INVALID", evidence_id, {"reason": "quote hash"}))
    return out


def check_anchor_validity(state: GraphState, upstream: UpstreamRecords) -> list[InvariantViolation]:
    cited: set[str] = set()
    for key, props in state.nodes.local.items():
        cited |= _cited_evidence(key, props)
    return _anchor_violations(state, upstream, cited)


# ------------------------------------------------------------------ REDIRECT_INCONSISTENT


def _retired_concepts(state: GraphState) -> dict[str, dict[str, Any]]:
    return {
        nid: props for (label, nid), props in state.nodes.local.items()
        if label == NodeLabel.LOCAL_CONCEPT.value and props.get("record_status") == RecordStatus.MERGED.value
    }


def _edge_on_retired(key: tuple[str, Any, Any], ep: dict[str, Any], retired: Any) -> list[InvariantViolation]:
    etype, src, tgt = key
    if etype not in _REFERENCING or ep.get("record_status") not in _VISIBLE:
        return []
    return [InvariantViolation("REDIRECT_INCONSISTENT", f"{etype}:{src[1]}->{tgt[1]}",
                               {"reason": "active edge on retired concept"})
            for end in (src, tgt) if end[0] == NodeLabel.LOCAL_CONCEPT.value and end[1] in retired]


def _node_refs_retired(key: tuple[str, str], props: dict[str, Any], retired: Any) -> list[InvariantViolation]:
    if props.get("record_status", "ACTIVE") not in _VISIBLE:
        return []
    out = []
    for f in ("target_ref", "subject_ref", "object_ref"):
        ref = props.get(f)
        if isinstance(ref, dict) and ref.get("kind") == "LOCAL_CONCEPT" and ref.get("id") in retired:
            out.append(InvariantViolation("REDIRECT_INCONSISTENT", f"{key[0]}:{key[1]}",
                                          {"reason": f"{f} references a retired concept"}))
    return out


def check_redirect_consistency(state: GraphState) -> list[InvariantViolation]:
    out = []
    retired = _retired_concepts(state)
    for nid, props in retired.items():
        key = (NodeLabel.LOCAL_CONCEPT.value, nid)
        redirects = [tgt for (etype, src, tgt), ep in state.edges.local.items()
                     if etype == EdgeType.SUPERSEDED_BY.value and src == key and ep.get("record_status") in _VISIBLE]
        if len(redirects) != 1 or redirects[0][1] != props.get("merged_into"):
            out.append(InvariantViolation("REDIRECT_INCONSISTENT", nid, {"redirects": [r[1] for r in redirects],
                                                                         "merged_into": props.get("merged_into")}))
            continue
        seen, current = {nid}, props.get("merged_into")
        while current in retired:
            if current in seen:
                out.append(InvariantViolation("REDIRECT_INCONSISTENT", nid, {"reason": "cycle"}))
                break
            seen.add(current)
            current = retired[current].get("merged_into")
        else:
            final = state.nodes.get((NodeLabel.LOCAL_CONCEPT.value, current)) or {}
            if final.get("record_status") not in _VISIBLE:
                out.append(InvariantViolation("REDIRECT_INCONSISTENT", nid, {"reason": "dangling", "to": current}))
    if not retired:
        return out  # nothing can reference a retired concept
    for key, ep in state.edges.local.items():
        out += _edge_on_retired(key, ep, retired)
    for key, props in state.nodes.local.items():
        out += _node_refs_retired(key, props, retired)
    return out


# ------------------------------------------------------------------ LANGUAGE_SCOPE_VIOLATED


_SCOPED_INFO_EDGES = {EdgeType.DENOTES.value, EdgeType.DESCRIBES.value, EdgeType.ABOUT_SUBJECT.value,
                      EdgeType.ABOUT_OBJECT.value}
_LOCAL_LOCAL_EDGES = {EdgeType.CONCEPT_RELATION.value, EdgeType.CANDIDATE_MATCH.value, EdgeType.SUPERSEDED_BY.value}


def _language_violation(state: GraphState, key: tuple[str, Any, Any], ep: dict[str, Any]) -> InvariantViolation | None:
    etype, src, tgt = key
    local_concept = NodeLabel.LOCAL_CONCEPT.value
    if ep.get("record_status") not in _VISIBLE or tgt[0] != local_concept:
        return None
    target_lang = (state.nodes.get(tgt) or {}).get("language")
    if etype in _SCOPED_INFO_EDGES:
        source_lang = ep.get("language") or (state.nodes.get(src) or {}).get("language")
        if source_lang is not None and source_lang != target_lang:
            return InvariantViolation("LANGUAGE_SCOPE_VIOLATED", f"{etype}:{src[1]}->{tgt[1]}",
                                      {"information_language": source_lang, "concept_language": target_lang})
    elif etype in _LOCAL_LOCAL_EDGES and src[0] == local_concept:
        source_lang = (state.nodes.get(src) or {}).get("language")
        if source_lang != target_lang:
            return InvariantViolation("LANGUAGE_SCOPE_VIOLATED", f"{etype}:{src[1]}->{tgt[1]}",
                                      {"source_language": source_lang, "target_language": target_lang})
    return None


def check_language_scope(state: GraphState) -> list[InvariantViolation]:
    return [v for key, ep in state.edges.local.items() if (v := _language_violation(state, key, ep)) is not None]


def check_graph_invariants(
    state: GraphState, *, mesh_baseline: frozenset[Statement], upstream: UpstreamRecords
) -> list[InvariantViolation]:
    return [
        *check_mesh_immutability(state, mesh_baseline),
        *check_layer_disjoint(state),
        *check_anchor_validity(state, upstream),
        *check_redirect_consistency(state),
        *check_language_scope(state),
    ]


# ------------------------------------------------------------------ incremental


class IncrementalInvariantChecker:
    """`check_graph_invariants` after one step, re-checking only the entries the step's ops wrote.

    Each per-entry check reads the entry and its neighbourhood: an edge reads its endpoints (language
    scope), so a written node re-checks its incident edges; a record reads its evidence anchors (which are
    never rewritten: Evidence nodes are ENSURE_NODE). Given that the graph before the step satisfied every
    invariant, the graph after it violates one iff a written entry or an edge incident to a written node
    does. Two cases fall back to a graph-wide check: an official write (MeSH import: everything), and a
    change of the merge structure — a concept retired or revived, a redirect edge written, or a redirect
    target written (the redirect check follows chains and finds every reference to a retired concept).
    `CycleRunner` also runs `check_graph_invariants` once per cycle.
    """

    def __init__(self, state: GraphState, *, mesh_baseline: frozenset[Statement], upstream: UpstreamRecords):
        self.mesh_baseline, self.upstream = mesh_baseline, upstream
        self._incident: dict[Any, set[Any]] = {}
        for key in state.edges.local:
            self._link(key)
        # retired local concept -> the concept it was merged into
        self._retired: dict[str, Any] = {nid: props.get("merged_into") for nid, props in _retired_concepts(state).items()}

    def _link(self, key: tuple[str, Any, Any]) -> None:
        self._incident.setdefault(key[1], set()).add(key)
        self._incident.setdefault(key[2], set()).add(key)

    def check(self, state: GraphState, ops: Iterable[PatchOp]) -> list[InvariantViolation]:
        """Violations of `state` = the graph after `ops` (the resolved ops of one or more commits)."""
        nodes, edges = touched_keys(ops)
        for key in edges:
            if key[0] not in _OFFICIAL_EDGE_TYPES:
                self._link(key)
        concept = NodeLabel.LOCAL_CONCEPT.value
        touched_concepts = {nid for (label, nid) in nodes if label == concept}
        retired_now: dict[str, Any] = {}
        for nid in touched_concepts:
            props = state.nodes.local.get((concept, nid))
            if props is not None and props.get("record_status") == RecordStatus.MERGED.value:
                retired_now[nid] = props.get("merged_into")
        structural = (
            any(self._retired.get(nid, _ABSENT) != retired_now.get(nid, _ABSENT) for nid in touched_concepts)
            or any(k[0] == EdgeType.SUPERSEDED_BY.value for k in edges)
            or bool(touched_concepts & set(self._retired.values()))
        )
        for nid in touched_concepts:
            if nid in retired_now:
                self._retired[nid] = retired_now[nid]
            else:
                self._retired.pop(nid, None)
        official = (any(NodeLabel(k[0]) in OFFICIAL_LABELS for k in nodes)
                    or any(k[0] in _OFFICIAL_EDGE_TYPES for k in edges))
        if official:
            return check_graph_invariants(state, mesh_baseline=self.mesh_baseline, upstream=self.upstream)

        local_nodes = {k: p for k in sorted(nodes) if (p := state.nodes.local.get(k)) is not None}
        scope = set(edges)
        for key in nodes:
            scope |= self._incident.get(key, set())
        local_edges = {k: p for k in sorted(scope) if (p := state.edges.local.get(k)) is not None}

        out = [*check_mesh_immutability(state, self.mesh_baseline), *_official_layer_overlap(state)]
        out += [v for k, p in local_nodes.items() if (v := _layer_node_violation(k, p)) is not None]
        out += [v for k, p in local_edges.items() if k in edges and (v := _layer_edge_violation(k, p)) is not None]
        cited: set[str] = set()
        for k, p in local_nodes.items():
            cited |= _cited_evidence(k, p)
        out += _anchor_violations(state, self.upstream, cited)
        if structural:
            out += check_redirect_consistency(state)
        elif self._retired:
            for k, p in local_edges.items():
                out += _edge_on_retired(k, p, self._retired)
            for k, p in local_nodes.items():
                out += _node_refs_retired(k, p, self._retired)
        out += [v for k, p in local_edges.items() if (v := _language_violation(state, k, p)) is not None]
        return out


_ABSENT = object()
