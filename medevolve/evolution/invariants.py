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
"""

from __future__ import annotations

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
    RecordStatus,
)
from medevolve.domain.hashing import sha256_hex
from medevolve.domain.ports import UpstreamRecords
from medevolve.evolution.statements import Statement, official_statements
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
    if current == baseline:
        return []
    return [InvariantViolation("MESH_MUTATED", "official-layer", {
        "added": sorted(str(s) for s in current - baseline)[:20],
        "removed": sorted(str(s) for s in baseline - current)[:20],
    })]


def check_layer_disjoint(state: GraphState) -> list[InvariantViolation]:
    """Official entries are checked once per official layer (read-only between MeSH imports)."""
    return [*official_cached(state, "layer_overlap", lambda: _check_layer_disjoint(state, official=True)),
            *_check_layer_disjoint(state, official=False)]


def _check_layer_disjoint(state: GraphState, *, official: bool) -> list[InvariantViolation]:
    nodes = state.nodes.official if official else state.nodes.local
    edges = state.edges.official if official else state.edges.local
    out = []
    for (label, nid), props in nodes.items():
        lbl = NodeLabel(label)
        if lbl in OFFICIAL_LABELS:
            if props.get("origin") != "NLM":
                out.append(InvariantViolation("LAYER_OVERLAP", f"{label}:{nid}", {"origin": props.get("origin")}))
        elif lbl not in PROVENANCE_LABELS and props.get("origin") != "MEDEVOLVE":
            out.append(InvariantViolation("LAYER_OVERLAP", f"{label}:{nid}", {"origin": props.get("origin")}))
    for (etype, src, tgt), props in edges.items():
        if etype in _OFFICIAL_EDGE_TYPES:
            if props.get("origin") != "NLM":
                out.append(InvariantViolation("LAYER_OVERLAP", f"{etype}:{src[1]}->{tgt[1]}",
                                              {"origin": props.get("origin")}))
        elif NodeLabel(src[0]) in OFFICIAL_LABELS:
            # A local edge hanging off an official record would be an edit of the MeSH record.
            out.append(InvariantViolation("LAYER_OVERLAP", f"{etype}:{src[1]}->{tgt[1]}", {"reason": "official source"}))
        elif NodeLabel(src[0]) not in PROVENANCE_LABELS and props.get("origin") != "MEDEVOLVE":
            out.append(InvariantViolation("LAYER_OVERLAP", f"{etype}:{src[1]}->{tgt[1]}",
                                          {"origin": props.get("origin")}))
    return out


def check_anchor_validity(state: GraphState, upstream: UpstreamRecords) -> list[InvariantViolation]:
    out = []
    cited: set[str] = set()
    for (label, nid), props in state.nodes.local.items():
        if NodeLabel(label) in OFFICIAL_LABELS or NodeLabel(label) in PROVENANCE_LABELS or props.get("seeded"):
            continue
        if props.get("record_status", "ACTIVE") in _VISIBLE:
            cited |= set(props.get("evidence_ids", []))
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


def check_redirect_consistency(state: GraphState) -> list[InvariantViolation]:
    out = []
    retired: dict[str, dict[str, Any]] = {
        nid: props for (label, nid), props in state.nodes.local.items()
        if label == NodeLabel.LOCAL_CONCEPT.value and props.get("record_status") == RecordStatus.MERGED.value
    }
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
    for (etype, src, tgt), ep in state.edges.local.items():
        if etype in _REFERENCING and ep.get("record_status") in _VISIBLE:
            for end in (src, tgt):
                if end[0] == NodeLabel.LOCAL_CONCEPT.value and end[1] in retired:
                    out.append(InvariantViolation("REDIRECT_INCONSISTENT", f"{etype}:{src[1]}->{tgt[1]}",
                                                  {"reason": "active edge on retired concept"}))
    for (label, nid), props in state.nodes.local.items():
        if props.get("record_status", "ACTIVE") not in _VISIBLE:
            continue
        for f in ("target_ref", "subject_ref", "object_ref"):
            ref = props.get(f)
            if isinstance(ref, dict) and ref.get("kind") == "LOCAL_CONCEPT" and ref.get("id") in retired:
                out.append(InvariantViolation("REDIRECT_INCONSISTENT", f"{label}:{nid}",
                                              {"reason": f"{f} references a retired concept"}))
    return out


_SCOPED_INFO_EDGES = {EdgeType.DENOTES.value, EdgeType.DESCRIBES.value, EdgeType.ABOUT_SUBJECT.value,
                      EdgeType.ABOUT_OBJECT.value}
_LOCAL_LOCAL_EDGES = {EdgeType.CONCEPT_RELATION.value, EdgeType.CANDIDATE_MATCH.value, EdgeType.SUPERSEDED_BY.value}


def check_language_scope(state: GraphState) -> list[InvariantViolation]:
    out = []
    local_concept = NodeLabel.LOCAL_CONCEPT.value
    for (etype, src, tgt), ep in state.edges.local.items():
        if ep.get("record_status") not in _VISIBLE or tgt[0] != local_concept:
            continue
        target_lang = (state.nodes.get(tgt) or {}).get("language")
        if etype in _SCOPED_INFO_EDGES:
            source_lang = ep.get("language") or (state.nodes.get(src) or {}).get("language")
            if source_lang is not None and source_lang != target_lang:
                out.append(InvariantViolation("LANGUAGE_SCOPE_VIOLATED", f"{etype}:{src[1]}->{tgt[1]}",
                                              {"information_language": source_lang, "concept_language": target_lang}))
        elif etype in _LOCAL_LOCAL_EDGES and src[0] == local_concept:
            source_lang = (state.nodes.get(src) or {}).get("language")
            if source_lang != target_lang:
                out.append(InvariantViolation("LANGUAGE_SCOPE_VIOLATED", f"{etype}:{src[1]}->{tgt[1]}",
                                              {"source_language": source_lang, "target_language": target_lang}))
    return out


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
