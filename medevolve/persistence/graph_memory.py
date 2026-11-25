"""In-memory graph projection standing in for Neo4j (§10.1, §10.7) — the store Module 6 writes.

* Property graph: nodes keyed by (label, normalized id) — the Neo4j uniqueness constraints of
  §10.7 — and edges keyed by (type, source, target). `MERGE`-style ops never duplicate a record.
* Every commit is atomic (ops run on a copy, swapped in at the end), bumps the KG revision by one,
  and is keyed by `update_event_id`: re-committing the same id returns the stored commit (the
  "applied_events" check of §13.2), so a lost ACK never produces a second change.
* Each commit records its *footprint*: the lookup keys whose answers the change can alter
  (lexical surface, concept, description target, claim S/P/O, ...). Module 6 uses it to prove that
  intermediate commits cannot have changed what a validation read (§13.3).
* History: the base state plus every resolved commit is kept, so the graph can be reconstructed
  at any revision (E2E-05) and old MeSH snapshots stay reproducible (§9.4 step 6).
* `snapshot()` returns a read-only `KGSnapshotReader`/`AlignmentKGReader` at one revision, with the
  same semantics as the fixture reader modules 3–5 are tested with (it is built through it).
"""

from __future__ import annotations

import copy
import json
from collections import OrderedDict
from collections.abc import Callable, ItemsView, Iterable, Iterator, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from medevolve.domain.enums import RefKind
from medevolve.domain.normalization import description_content_hash, normalize_surface, qualifiers_hash
from medevolve.domain.refs import Ref, concept_ref_from_uri
from medevolve.domain.evolution import (
    OFFICIAL_EDGES,
    OFFICIAL_LABELS,
    PROVENANCE_LABELS,
    VISIBLE_STATUSES,
    EdgeKey,
    EdgeType,
    NodeKey,
    NodeLabel,
    PatchOp,
    RecordStatus,
    UpdateKind,
)
from medevolve.persistence.memory import InMemoryKGSnapshot, OfficialIndex

NodeId = tuple[str, str]
EdgeId = tuple[str, NodeId, NodeId]

REF_LABELS: dict[RefKind, NodeLabel] = {
    RefKind.MESH_RECORD: NodeLabel.MESH_RECORD,
    RefKind.LOCAL_CONCEPT: NodeLabel.LOCAL_CONCEPT,
    RefKind.LEXICAL_TERM: NodeLabel.LEXICAL_TERM,
    RefKind.DESCRIPTION: NodeLabel.DESCRIPTION,
    RefKind.MEDICAL_CLAIM: NodeLabel.MEDICAL_CLAIM,
}
LABEL_REFS: dict[NodeLabel, RefKind] = {v: k for k, v in REF_LABELS.items()}

# Footprint key matching any key: a MeSH import changes what every lookup may return.
ALL_KEYS = "*"


class GraphWriteError(RuntimeError):
    """Base class of errors raised by a commit. Nothing was written."""


class StaleGraphRevision(GraphWriteError):
    """The graph is not at the revision the commit was prepared against (§13.3)."""


class PatchPreconditionFailed(GraphWriteError):
    """An op's precondition does not hold on the current graph (e.g. the record already exists)."""


class OfficialGraphWriteRefused(GraphWriteError):
    """A non-import commit touches official MeSH nodes/edges (§9.2 rule 1)."""


def node_key_for(ref: Ref) -> NodeKey:
    if ref.kind not in REF_LABELS:
        raise ValueError(f"{ref.kind} is not a graph entity")
    return NodeKey(label=REF_LABELS[ref.kind], id=ref.id)


def ref_for(node: NodeKey) -> Ref | None:
    kind = LABEL_REFS.get(node.label)
    return Ref(kind=kind, id=node.id) if kind else None


def mesh_term_id(mesh_id: str, label: str, lang: str) -> str:
    return f"{mesh_id}|{lang}|{label}"


# ------------------------------------------------------------------ footprint keys


def concept_key(ref: Ref) -> str:
    return f"concept:{ref.key()}"


def entity_key(ref: Ref) -> str:
    return f"entity:{ref.key()}"


def lexical_key(surface_norm: str, language: str) -> str:
    return f"lex:{surface_norm}|{language}"


def description_key(target: Ref, language: str) -> str:
    return f"desc:{target.key()}|{language}"


def claim_key(subject: Ref, predicate: str, obj: Ref) -> str:
    return f"claim:{subject.key()}|{predicate}|{obj.key()}"


def local_label_key(label_norm: str, language: str) -> str:
    return f"lclabel:{label_norm}|{language}"


def relation_key(source: Ref) -> str:
    """Typed relations (CONCEPT_RELATION) leaving `source`: what `find_concept_relations` reads."""
    return f"rel:{source.key()}"


def _ref(raw: Any) -> Ref:
    return raw if isinstance(raw, Ref) else Ref.model_validate(raw)


# ------------------------------------------------------------------ state


class FrozenProps(dict):  # type: ignore[type-arg]
    """Properties of an official MeSH node/edge. The official layer is shared between graph states
    (copies, history, snapshots), so its entries are never edited in place: a MeSH import replaces
    the entry (`GraphState.apply`, or item assignment on `nodes`/`edges`), which copies the layer."""

    __slots__ = ()

    def _read_only(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("official MeSH properties are read-only; replace the entry (MeSH import job)")

    __setitem__ = __delitem__ = _read_only
    update = pop = popitem = clear = setdefault = __ior__ = _read_only  # type: ignore[assignment]

    def __copy__(self) -> dict[str, Any]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        return copy.deepcopy(dict(self), memo)


class _Version:
    """Identity of one official-layer content; replaced on every official write."""

    __slots__ = ("__weakref__",)


def _official_node(key: NodeId) -> bool:
    return key[0] in _OFFICIAL_LABEL_VALUES


def _official_edge(key: EdgeId) -> bool:
    return key[0] in _OFFICIAL_EDGE_VALUES


_OFFICIAL_LABEL_VALUES = frozenset(label.value for label in OFFICIAL_LABELS)
_OFFICIAL_EDGE_VALUES = frozenset(etype.value for etype in OFFICIAL_EDGES)


class _LayerItems(ItemsView):  # type: ignore[type-arg]
    def __iter__(self) -> Iterator[tuple[Any, dict[str, Any]]]:
        layer: _Layer = self._mapping  # type: ignore[assignment]
        yield from layer.official.items()
        yield from layer.local.items()


class _Layer(MutableMapping):  # type: ignore[type-arg]
    """Nodes (or edges) of a graph state: official MeSH entries + local entries, routed by label/type.

    The official dict is shared by every copy until one of them writes an official entry (copy on
    write); local entries are deep-copied per state, as before. `version` changes with the official
    content, so readers can cache what they derive from it (MeSH is ~1M entries with SCRs).
    """

    def __init__(self, is_official: Any, official: dict[Any, FrozenProps] | None = None,
                 local: dict[Any, dict[str, Any]] | None = None, *, version: _Version | None = None):
        self._is_official = is_official
        self._owned = official is None
        self.official: dict[Any, FrozenProps] = {} if official is None else official
        self.local: dict[Any, dict[str, Any]] = {} if local is None else local
        self.version = version or _Version()

    def fork(self) -> _Layer:
        self._owned = False  # both sides now share `official`: either one copies it before writing
        return _Layer(self._is_official, self.official, copy.deepcopy(self.local), version=self.version)

    def _own_official(self) -> None:
        if not self._owned:
            self.official = dict(self.official)
            self._owned = True
        self.version = _Version()

    def __getitem__(self, key: Any) -> dict[str, Any]:
        return (self.official if self._is_official(key) else self.local)[key]

    def get(self, key: Any, default: Any = None) -> Any:
        return (self.official if self._is_official(key) else self.local).get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in (self.official if self._is_official(key) else self.local)

    def __setitem__(self, key: Any, value: dict[str, Any]) -> None:
        if self._is_official(key):
            self._own_official()
            self.official[key] = value if isinstance(value, FrozenProps) else FrozenProps(value)
        else:
            self.local[key] = value

    def __delitem__(self, key: Any) -> None:
        if self._is_official(key):
            self._own_official()
            del self.official[key]
        else:
            del self.local[key]

    def __iter__(self) -> Iterator[Any]:
        yield from self.official
        yield from self.local

    def __len__(self) -> int:
        return len(self.official) + len(self.local)

    def items(self) -> _LayerItems:  # type: ignore[override]
        return _LayerItems(self)


@dataclass
class GraphState:
    revision: int
    mesh_snapshot_id: str
    nodes: _Layer = field(default_factory=lambda: _Layer(_official_node))
    edges: _Layer = field(default_factory=lambda: _Layer(_official_edge))

    def __post_init__(self) -> None:
        if not isinstance(self.nodes, _Layer):
            raw, self.nodes = self.nodes, _Layer(_official_node)
            self.nodes.update(raw)
        if not isinstance(self.edges, _Layer):
            raw, self.edges = self.edges, _Layer(_official_edge)
            self.edges.update(raw)

    def copy(self) -> GraphState:
        return GraphState(self.revision, self.mesh_snapshot_id, self.nodes.fork(), self.edges.fork())

    @property
    def official_token(self) -> tuple[_Version, _Version, str]:
        """Same token ⇒ same official MeSH layer (entries are read-only, writes replace the version)."""
        return self.nodes.version, self.edges.version, self.mesh_snapshot_id

    # -------------------------------------------------------------- reads

    def node(self, key: NodeKey) -> dict[str, Any] | None:
        return self.nodes.get(key.key())

    def edge(self, key: EdgeKey) -> dict[str, Any] | None:
        return self.edges.get(key.key())

    def has_visible_node(self, key: NodeKey) -> bool:
        props = self.node(key)
        return props is not None and props.get("record_status", RecordStatus.ACTIVE.value) in VISIBLE_STATUSES

    def iter_nodes(self, label: NodeLabel) -> Iterator[tuple[NodeKey, dict[str, Any]]]:
        layer = self.nodes.official if label in OFFICIAL_LABELS else self.nodes.local
        for (lbl, nid), props in layer.items():
            if lbl == label.value:
                yield NodeKey(label=label, id=nid), props

    def iter_edges(
        self,
        *,
        types: Iterable[EdgeType] | None = None,
        source: NodeKey | None = None,
        target: NodeKey | None = None,
    ) -> Iterator[tuple[EdgeKey, dict[str, Any]]]:
        wanted = {t.value for t in types} if types is not None else None
        src = source.key() if source else None
        tgt = target.key() if target else None
        if wanted is None:
            layer: Iterable[tuple[EdgeId, dict[str, Any]]] = self.edges.items()
        elif wanted <= _OFFICIAL_EDGE_VALUES:
            layer = self.edges.official.items()
        elif not wanted & _OFFICIAL_EDGE_VALUES:
            layer = self.edges.local.items()
        else:
            layer = self.edges.items()
        for (etype, s, t), props in layer:
            if wanted is not None and etype not in wanted:
                continue
            if src is not None and s != src:
                continue
            if tgt is not None and t != tgt:
                continue
            yield (
                EdgeKey(
                    type=EdgeType(etype),
                    source=NodeKey(label=NodeLabel(s[0]), id=s[1]),
                    target=NodeKey(label=NodeLabel(t[0]), id=t[1]),
                ),
                props,
            )

    def concept_visible(self, ref: Ref) -> bool:
        if ref.kind is RefKind.MESH_RECORD:
            props = self.node(NodeKey(label=NodeLabel.MESH_RECORD, id=ref.id))
            return bool(props) and props.get("active", True) and props.get("record_status") == RecordStatus.ACTIVE
        if ref.kind is RefKind.LOCAL_CONCEPT:
            return self.has_visible_node(NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=ref.id))
        return False

    # -------------------------------------------------------------- footprint

    def footprint(self, op: PatchOp) -> set[str]:
        """Lookup keys whose answers this op can change (evaluated on the state the op ran on)."""
        if op.node is not None:
            return self._node_footprint(op.node, {**(self.node(op.node) or {}), **op.props})
        assert op.edge is not None
        e = op.edge
        if e.type in OFFICIAL_EDGES:
            return {ALL_KEYS}
        if e.source.label in PROVENANCE_LABELS:
            return set()
        if e.type is EdgeType.CONCEPT_RELATION:
            # Only changes what the relation lookup of its source returns, not the concepts.
            source = ref_for(e.source)
            return {relation_key(source)} if source else set()
        return self._node_footprint(e.source, self.node(e.source) or {})

    def _node_footprint(self, key: NodeKey, props: dict[str, Any]) -> set[str]:
        label = key.label
        if label in OFFICIAL_LABELS:
            return {ALL_KEYS}
        if label in PROVENANCE_LABELS:
            return set()
        ref = ref_for(key)
        assert ref is not None
        keys = {entity_key(ref)}
        if label is NodeLabel.LOCAL_CONCEPT:
            keys.add(concept_key(ref))
            if "label_norm" in props:
                keys.add(local_label_key(props["label_norm"], props["language"]))
        elif label is NodeLabel.LEXICAL_TERM and "surface_norm" in props:
            keys.add(lexical_key(props["surface_norm"], props["language"]))
        elif label is NodeLabel.DESCRIPTION and "target_ref" in props:
            keys.add(description_key(_ref(props["target_ref"]), props["language"]))
        elif label is NodeLabel.MEDICAL_CLAIM and "subject_ref" in props:
            keys.add(claim_key(_ref(props["subject_ref"]), props["predicate"], _ref(props["object_ref"])))
        return keys

    # -------------------------------------------------------------- writes

    def apply(self, op: PatchOp) -> PatchOp:
        """Run one op in place; return it with `before`/`created` resolved (for the inverse patch)."""
        if op.op in ("CREATE_NODE", "ENSURE_NODE", "SET_NODE_PROPS"):
            if op.node is None:
                raise PatchPreconditionFailed(f"{op.op} needs a node key")
            key = op.node.key()
            existing = self.nodes.get(key)
            if op.op == "CREATE_NODE":
                if existing is not None:
                    raise PatchPreconditionFailed(f"node {key} already exists")
                self.nodes[key] = {"record_status": RecordStatus.ACTIVE.value, **op.props, "created_in_revision": self.revision}
                return op.model_copy(update={"created": True, "before": None})
            if op.op == "ENSURE_NODE":
                if existing is not None:
                    return op.model_copy(update={"created": False, "before": {}})
                self.nodes[key] = {"record_status": RecordStatus.ACTIVE.value, **op.props, "created_in_revision": self.revision}
                return op.model_copy(update={"created": True, "before": None})
            if existing is None:
                raise PatchPreconditionFailed(f"node {key} does not exist")
            before = {k: copy.deepcopy(existing.get(k)) for k in op.props}
            if isinstance(existing, FrozenProps):
                self.nodes[key] = {**existing, **copy.deepcopy(op.props)}
            else:
                existing.update(copy.deepcopy(op.props))
            return op.model_copy(update={"created": False, "before": before})

        if op.edge is None:
            raise PatchPreconditionFailed(f"{op.op} needs an edge key")
        for endpoint in (op.edge.source, op.edge.target):
            if endpoint.key() not in self.nodes:
                raise PatchPreconditionFailed(f"edge endpoint {endpoint.key()} does not exist")
        key = op.edge.key()
        existing = self.edges.get(key)
        if op.op == "UPSERT_EDGE":
            if existing is None:
                self.edges[key] = {"record_status": RecordStatus.ACTIVE.value, **op.props, "created_in_revision": self.revision}
                return op.model_copy(update={"created": True, "before": None})
        elif existing is None:
            raise PatchPreconditionFailed(f"edge {key} does not exist")
        assert existing is not None
        before = {k: copy.deepcopy(existing.get(k)) for k in op.props}
        if isinstance(existing, FrozenProps):
            self.edges[key] = {**existing, **copy.deepcopy(op.props)}
        else:
            existing.update(copy.deepcopy(op.props))
        return op.model_copy(update={"created": False, "before": before})

    # -------------------------------------------------------------- fixture projection

    def mesh_records_fixture(self, *, visible_only: bool = True) -> list[dict[str, Any]]:
        """`mesh_records` of the fixture format: every (visible) MeSH record with its active terms."""
        active = RecordStatus.ACTIVE.value
        record_label, has_term = NodeLabel.MESH_RECORD.value, EdgeType.HAS_TERM.value
        terms_of: dict[str, list[dict[str, str]]] = {}
        for (etype, src, tgt), props in self.edges.official.items():
            if etype != has_term:
                continue
            term = self.nodes.get(tgt) or {}
            if props.get("record_status") == active and term.get("record_status") == active:
                terms_of.setdefault(src[1], []).append({"label": term["label"], "lang": term["lang"]})
        records = sorted(
            nid for (lbl, nid), props in self.nodes.official.items()
            if lbl == record_label
            and (not visible_only or (props.get("active", True) and props.get("record_status") == active))
        )
        return [{"mesh_uri": nid, "terms": sorted(terms_of.get(nid, []), key=lambda t: (t["lang"], t["label"]))}
                for nid in records]

    def to_fixture(self, *, visible_only: bool = True, include_mesh: bool = True) -> dict[str, Any]:
        """The KG snapshot fixture format of `InMemoryKGSnapshot` (what modules 3–5 read)."""

        def shown(props: dict[str, Any]) -> bool:
            return not visible_only or props.get("record_status", RecordStatus.ACTIVE.value) in VISIBLE_STATUSES

        mesh_records = self.mesh_records_fixture(visible_only=visible_only) if include_mesh else []
        local_concepts = [
            {
                "local_concept_id": key.id,
                "preferred_label": props["preferred_label"],
                "language": props["language"],
                "status": props.get("status", "PROVISIONAL"),
                **({"entity_type": props["entity_type"]} if props.get("entity_type") else {}),
            }
            for key, props in sorted(self.iter_nodes(NodeLabel.LOCAL_CONCEPT), key=lambda kv: kv[0].id)
            if shown(props)
        ]
        lexical_terms = []
        for key, props in sorted(self.iter_nodes(NodeLabel.LEXICAL_TERM), key=lambda kv: kv[0].id):
            if not shown(props):
                continue
            denotes = sorted(
                e.target.id for e, eprops in self.iter_edges(types=[EdgeType.DENOTES], source=key) if shown(eprops)
            )
            lexical_terms.append(
                {
                    "term_id": key.id,
                    "surface": props["surface"],
                    "lang": props["language"],
                    "term_type": props.get("term_type", "SYNONYM"),
                    "denotes": denotes,
                    "evidence_ids": sorted(props.get("evidence_ids", [])),
                }
            )
        descriptions = [
            {
                "description_id": key.id,
                "target": _ref(props["target_ref"]).id,
                "text": props["text"],
                "lang": props["language"],
                "description_type": props.get("description_type", "GENERAL"),
                "evidence_ids": sorted(props.get("evidence_ids", [])),
            }
            for key, props in sorted(self.iter_nodes(NodeLabel.DESCRIPTION), key=lambda kv: kv[0].id)
            if shown(props)
        ]
        claims = [
            {
                "claim_id": key.id,
                "subject": _ref(props["subject_ref"]).id,
                "predicate": props["predicate"],
                "object": _ref(props["object_ref"]).id,
                "polarity": props.get("polarity", "POSITIVE"),
                "modality": props.get("modality", "ASSERTED"),
                "qualifiers": props.get("qualifiers", []),
                "evidence_ids": sorted(props.get("evidence_ids", [])),
                **({"lang": props["language"]} if props.get("language") else {}),
            }
            for key, props in sorted(self.iter_nodes(NodeLabel.MEDICAL_CLAIM), key=lambda kv: kv[0].id)
            if shown(props)
        ]
        out: dict[str, Any] = {
            "revision": self.revision,
            "mesh_snapshot_id": self.mesh_snapshot_id,
            "mesh_records": mesh_records,
            "local_concepts": local_concepts,
            "lexical_terms": lexical_terms,
            "descriptions": descriptions,
            "claims": claims,
        }
        relations = [
            {
                "source": ekey.source.id,
                "relation": props["relation"],
                "target": ekey.target.id,
                "evidence_ids": sorted(props.get("evidence_ids", [])),
            }
            for ekey, props in sorted(self.iter_edges(types=[EdgeType.CONCEPT_RELATION]), key=lambda kv: kv[0].key())
            if shown(props)
        ]
        if relations:
            out["concept_relations"] = relations
        redirects = [
            {"from": key.id, "to": props["merged_into"]}
            for key, props in sorted(self.iter_nodes(NodeLabel.LOCAL_CONCEPT), key=lambda kv: kv[0].id)
            if props.get("record_status") == RecordStatus.MERGED and props.get("merged_into")
        ]
        if redirects:
            out["redirects"] = redirects
        return out

    def resolve_concept_key(self, ref: Ref) -> NodeKey | None:
        """Paper §2: a retired (MERGED) local concept resolves to its survivor through the redirects."""
        seen: set[str] = set()
        current = ref
        while not self.concept_visible(current):
            props = self.node(node_key_for(current)) if current.kind in REF_LABELS else None
            if not props or props.get("record_status") != RecordStatus.MERGED or not props.get("merged_into"):
                return None
            if current.id in seen:
                return None
            seen.add(current.id)
            current = Ref(kind=RefKind.LOCAL_CONCEPT, id=props["merged_into"])
        return node_key_for(current)


def state_from_fixture(data: dict[str, Any]) -> GraphState:
    """Bootstrap a projection from the KG fixture format (seed data: no per-record proposal)."""
    state = GraphState(revision=int(data["revision"]), mesh_snapshot_id=str(data["mesh_snapshot_id"]))
    active = RecordStatus.ACTIVE.value
    seed = {"origin": "MEDEVOLVE", "record_status": active, "seeded": True}

    def put_node(label: NodeLabel, nid: str, props: dict[str, Any]) -> NodeKey:
        key = NodeKey(label=label, id=nid)
        state.nodes[key.key()] = {**props, "created_in_revision": state.revision}
        return key

    def put_edge(etype: EdgeType, source: NodeKey, target: NodeKey, props: dict[str, Any]) -> None:
        state.edges[EdgeKey(type=etype, source=source, target=target).key()] = {
            **props, "created_in_revision": state.revision}

    for rec in data.get("mesh_records", []):
        ref = concept_ref_from_uri(rec["mesh_uri"])
        mkey = put_node(NodeLabel.MESH_RECORD, ref.id, {
            "mesh_uri": rec["mesh_uri"], "mesh_snapshot_id": state.mesh_snapshot_id, "active": True,
            "origin": "NLM", "record_status": active})
        for term in rec.get("terms", []):
            tkey = put_node(NodeLabel.MESH_TERM, mesh_term_id(ref.id, term["label"], term["lang"]), {
                "label": term["label"], "lang": term["lang"], "mesh_snapshot_id": state.mesh_snapshot_id,
                "origin": "NLM", "record_status": active})
            put_edge(EdgeType.HAS_TERM, mkey, tkey, {"origin": "NLM", "record_status": active})
    for lc in data.get("local_concepts", []):
        put_node(NodeLabel.LOCAL_CONCEPT, lc["local_concept_id"], {
            **seed, "preferred_label": lc["preferred_label"], "label_norm": normalize_surface(lc["preferred_label"]),
            "language": lc["language"], "status": lc.get("status", "PROVISIONAL"),
            "entity_type": lc.get("entity_type")})
    for t in data.get("lexical_terms", []):
        tkey = put_node(NodeLabel.LEXICAL_TERM, t["term_id"], {
            **seed, "surface": t["surface"], "surface_norm": normalize_surface(t["surface"]), "language": t["lang"],
            "term_type": t.get("term_type", "SYNONYM"), "evidence_ids": sorted(t.get("evidence_ids", []))})
        for uri in t.get("denotes", []):
            target = concept_ref_from_uri(uri)
            put_edge(EdgeType.DENOTES, tkey, node_key_for(target), {
                **seed, "mapping_type": "EXACT", "mapping_status": "ACCEPTED", "info_kind": "ALIAS",
                "target_ref": target.model_dump(mode="json"), "language": t["lang"]})
    for d in data.get("descriptions", []):
        target = concept_ref_from_uri(d["target"])
        dkey = put_node(NodeLabel.DESCRIPTION, d["description_id"], {
            **seed, "text": d["text"], "content_hash": description_content_hash(d["text"]), "language": d["lang"],
            "description_type": d.get("description_type", "GENERAL"), "target_ref": target.model_dump(mode="json"),
            "evidence_ids": sorted(d.get("evidence_ids", [])), "info_kind": "DESCRIPTION"})
        put_edge(EdgeType.DESCRIBES, dkey, node_key_for(target), seed)
    for c in data.get("claims", []):
        subject, obj = concept_ref_from_uri(c["subject"]), concept_ref_from_uri(c["object"])
        qualifiers = c.get("qualifiers", {})
        ckey = put_node(NodeLabel.MEDICAL_CLAIM, c["claim_id"], {
            **seed, "subject_ref": subject.model_dump(mode="json"), "predicate": c["predicate"],
            "object_ref": obj.model_dump(mode="json"), "polarity": c.get("polarity", "POSITIVE"),
            "modality": c.get("modality", "ASSERTED"), "qualifiers": qualifiers,
            "qualifiers_hash": qualifiers_hash(qualifiers), "evidence_ids": sorted(c.get("evidence_ids", [])),
            "info_kind": "CLAIM", **({"language": c["lang"]} if c.get("lang") else {})})
        put_edge(EdgeType.ABOUT_SUBJECT, ckey, node_key_for(subject), seed)
        put_edge(EdgeType.ABOUT_OBJECT, ckey, node_key_for(obj), seed)
    for r in data.get("concept_relations", []):
        source, target = concept_ref_from_uri(r["source"]), concept_ref_from_uri(r["target"])
        put_edge(EdgeType.CONCEPT_RELATION, node_key_for(source), node_key_for(target), {
            **seed, "relation": r["relation"], "evidence_ids": sorted(r.get("evidence_ids", []))})
    for r in data.get("redirects", []):
        retired, survivor = concept_ref_from_uri(r["from"]), concept_ref_from_uri(r["to"])
        rkey = node_key_for(retired)
        if rkey.key() not in state.nodes:
            # The fixture only names the retired id; it keeps its survivor's language.
            language = (state.nodes.get(node_key_for(survivor).key()) or {}).get("language", "vi")
            put_node(NodeLabel.LOCAL_CONCEPT, retired.id, {**seed, "preferred_label": retired.id,
                                                            "label_norm": normalize_surface(retired.id),
                                                            "language": language, "status": "PROVISIONAL"})
        state.nodes[rkey.key()].update({"record_status": RecordStatus.MERGED.value, "merged_into": survivor.id})
        put_edge(EdgeType.SUPERSEDED_BY, rkey, node_key_for(survivor), seed)
    return state


# ------------------------------------------------------------------ official-layer cache

# What readers derive from the official layer, per (official version, name). The layer is read-only
# between MeSH imports, so a run keeps one or two versions alive; old ones are dropped.
_OFFICIAL_CACHE: OrderedDict[tuple[Any, str], Any] = OrderedDict()
_OFFICIAL_CACHE_SIZE = 8


def official_cached(state: GraphState, name: str, build: Callable[[], Any]) -> Any:
    """`build()` once per official layer content (`GraphState.official_token`) and `name`."""
    key = (state.official_token, name)
    if key in _OFFICIAL_CACHE:
        _OFFICIAL_CACHE.move_to_end(key)
        return _OFFICIAL_CACHE[key]
    value = build()
    _OFFICIAL_CACHE[key] = value
    while len(_OFFICIAL_CACHE) > _OFFICIAL_CACHE_SIZE:
        _OFFICIAL_CACHE.popitem(last=False)
    return value


# ------------------------------------------------------------------ snapshot reader


class GraphSnapshot(InMemoryKGSnapshot):
    """Read-only view of the projection at one revision (`KGSnapshotReader` + `AlignmentKGReader`)."""

    def __init__(self, state: GraphState):
        official = official_cached(state, "kg_official_index",
                                   lambda: OfficialIndex.from_mesh_records(state.mesh_records_fixture(visible_only=True)))
        super().__init__(state.to_fixture(visible_only=True, include_mesh=False), official=official)
        self.state = state

    def node(self, ref: Ref) -> dict[str, Any] | None:
        props = self.state.node(node_key_for(ref))
        return copy.deepcopy(props) if props is not None else None


# ------------------------------------------------------------------ store


@dataclass(frozen=True)
class GraphCommit:
    """Row of `kg_revisions` (§10.5) + the resolved ops of the commit."""

    update_event_id: str
    kind: UpdateKind
    revision_before: int
    revision_after: int
    ops: tuple[PatchOp, ...]
    footprint: frozenset[str]
    mesh_snapshot_id: str
    proposal_id: str | None = None
    committed_at: str | None = None
    # What the writer needs to rebuild the SoR `update_events` row if it crashed right after the
    # graph commit (in Neo4j: properties of the `UpdateEvent` node, §10.7).
    metadata: dict[str, Any] = field(default_factory=dict)


class InMemoryGraphStore:
    def __init__(self, state: GraphState):
        self._base = state.copy()
        self._state = state.copy()
        self._commits: list[GraphCommit] = []
        self._by_event: dict[str, GraphCommit] = {}
        self._apply_by_proposal: dict[str, GraphCommit] = {}

    @classmethod
    def from_kg_fixture(cls, data: dict[str, Any]) -> InMemoryGraphStore:
        return cls(state_from_fixture(data))

    @classmethod
    def from_json_file(cls, path: str | Path) -> InMemoryGraphStore:
        return cls.from_kg_fixture(json.loads(Path(path).read_text(encoding="utf-8")))

    # -------------------------------------------------------------- reads

    @property
    def revision(self) -> int:
        return self._state.revision

    @property
    def mesh_snapshot_id(self) -> str:
        return self._state.mesh_snapshot_id

    @property
    def base_revision(self) -> int:
        return self._base.revision

    @property
    def state(self) -> GraphState:
        """The current state. Treat as read-only; writes go through `commit`."""
        return self._state

    def commits(self) -> list[GraphCommit]:
        return list(self._commits)

    def get_commit(self, update_event_id: str) -> GraphCommit | None:
        return self._by_event.get(update_event_id)

    def apply_commit_for(self, proposal_id: str) -> GraphCommit | None:
        return self._apply_by_proposal.get(proposal_id)

    def commits_since(self, revision: int) -> list[GraphCommit]:
        return [c for c in self._commits if c.revision_before >= revision]

    def state_at(self, revision: int | None = None) -> GraphState:
        if revision is None or revision == self.revision:
            return self._state.copy()
        if revision < self._base.revision or revision > self.revision:
            raise KeyError(f"revision {revision} is not in this store's history [{self._base.revision}, {self.revision}]")
        state = self._base.copy()
        for c in self._commits:
            if c.revision_after > revision:
                break
            state.revision = c.revision_after
            for op in c.ops:
                if op.op == "CREATE_NODE" and not op.created:
                    continue
                state.apply(op.model_copy(update={"before": None, "created": None}))
            state.mesh_snapshot_id = c.mesh_snapshot_id
        return state

    def snapshot(self, revision: int | None = None) -> GraphSnapshot:
        return GraphSnapshot(self.state_at(revision))

    def to_fixture(self, revision: int | None = None) -> dict[str, Any]:
        return self.state_at(revision).to_fixture()

    # -------------------------------------------------------------- writes

    def commit(
        self,
        update_event_id: str,
        ops: list[PatchOp],
        *,
        kind: UpdateKind,
        expected_revision: int,
        proposal_id: str | None = None,
        mesh_snapshot_id: str | None = None,
        allow_official: bool = False,
        committed_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[GraphCommit, bool]:
        """Apply `ops` atomically as revision `expected_revision + 1`. Returns (commit, created).

        Idempotent on `update_event_id` (and on `proposal_id` for APPLY): a retry after a lost ACK
        returns the stored commit instead of writing again.
        """
        existing = self._by_event.get(update_event_id)
        if existing is None and kind is UpdateKind.APPLY and proposal_id is not None:
            existing = self._apply_by_proposal.get(proposal_id)
        if existing is not None:
            return existing, False
        if self._state.revision != expected_revision:
            raise StaleGraphRevision(f"graph is at r{self._state.revision}, commit prepared for r{expected_revision}")
        if not allow_official:
            for op in ops:
                touched = [op.node] if op.node else [op.edge.source] if op.edge else []  # type: ignore[union-attr]
                if any(n.label in OFFICIAL_LABELS for n in touched) or (op.edge and op.edge.type in OFFICIAL_EDGES):
                    raise OfficialGraphWriteRefused(f"{kind} commit may not write official MeSH records: {op}")

        work = self._state.copy()
        work.revision = expected_revision + 1
        resolved: list[PatchOp] = []
        footprint: set[str] = set()
        for op in ops:
            footprint |= work.footprint(op)
            resolved.append(work.apply(op))
            footprint |= work.footprint(op)
        if mesh_snapshot_id is not None:
            work.mesh_snapshot_id = mesh_snapshot_id
        commit = GraphCommit(
            update_event_id=update_event_id,
            kind=kind,
            revision_before=expected_revision,
            revision_after=work.revision,
            ops=tuple(resolved),
            footprint=frozenset(footprint),
            mesh_snapshot_id=work.mesh_snapshot_id,
            proposal_id=proposal_id,
            committed_at=committed_at,
            metadata=copy.deepcopy(metadata or {}),
        )
        self._state = work
        self._commits.append(commit)
        self._by_event[update_event_id] = commit
        if kind is UpdateKind.APPLY and proposal_id is not None:
            self._apply_by_proposal[proposal_id] = commit
        return commit, True
