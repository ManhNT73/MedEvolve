"""Rule-based quality metrics of a KG update (no LLM, no embedding): G_0 → G_T local layer.

The scored set is Δ = the local records of G_T that G_0 does not have (by record id; typed relations by
(source, relation, target)). Records of G_0 that only gained evidence are counted as corroborations.
Every metric is a deterministic function of the run's files:

- Novelty — Δ records whose *content* G_0 does not already hold (normalized label / surface / claim key /
  hierarchy key); growth = |Δ| / |G_0| per section.
- Redundancy — Δ records whose content key collides with another record of G_T, near-duplicate concept
  labels (character-trigram Jaccard ≥ τ, same language), duplicates by concept label (claims whose
  endpoints carry the same labels), and hierarchy edges already implied by another path (local + MeSH tree).
- Ontology conformance — vocabulary (predicate, relation, term/description/entity type), referential
  integrity (endpoints exist, MeSH IDs in the pinned snapshot), language scope (VI–EN/VI–VI/ZH–EN/ZH–ZH),
  and the relation registry's domain/range (`type_pairs`). Local endpoints use the concept's entity type;
  MeSH endpoints use a coarse entity type ← MeSH tree category map (`TYPE_TREE_PREFIXES`) and are reported
  apart, because that map is a heuristic.
- Consistency (structural) — polarity contradictions (same claim POSITIVE and NEGATIVE), mutually
  exclusive predicates on one pair (`EXCLUSIVE_PREDICATES`, potential contradictions for review),
  BROADER/NARROWER contradictions, hierarchy cycles through local + MeSH tree edges, self loops, and
  aliases whose surface denotes two concepts. Semantic contradictions need a judge and are not covered.
- Evidence support — Δ records with evidence, whose evidence IDs resolve to Module 2 spans, whose spans
  re-verify against the document text (code points), whose content occurs in the cited quotes, and the
  number of independent documents / sources per record.
- Inter-annotator agreement — computed from existing judge labels (judgments.json of the claim precision
  evaluation, experiments/medevolve_kg_eval):
  pairwise Cohen κ and Gwet AC1 on validity (score ≥ 2), quadratic-weighted κ on the 0–3 scale, Fleiss κ.
  Gwet AC1 is reported because κ is unstable when nearly all triples are valid (prevalence paradox).

Guaranteed-by-construction checks (schema enums, anchors checked by Module 5/6) are expected at 100%; they
are kept as a regression check. The informative ones are domain/range, redundancy, novelty, hierarchy
cycles and independent support.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any

import yaml

SECTIONS = ("local_concepts", "lexical_terms", "descriptions", "claims", "concept_relations")
LOCAL_PREFIX = "MEDE:LC:"
MESH_PREFIX = "mesh:"
LOCAL_LANGUAGES = frozenset({"vi", "zh"})
TYPED_RELATIONS = frozenset({"BROADER", "NARROWER", "RELATED"})
TERM_TYPES = frozenset({"PREFERRED_LABEL", "SYNONYM", "ABBREVIATION"})
DESCRIPTION_TYPES = frozenset({"DEFINITION", "CHARACTERIZATION", "ETIOLOGY", "PREVENTION"})
CONCEPT_STATUSES = frozenset({"PROVISIONAL", "ACCEPTED", "NEEDS_REVALIDATION"})
POLARITIES = frozenset({"POSITIVE", "NEGATIVE"})
NEAR_DUPLICATE_THRESHOLDS = (0.9, 0.8)
EXAMPLES = 25

# Coarse entity type <- MeSH tree category (heuristic; only used for MeSH endpoints of claims).
# C = Diseases, C23.888 = Signs and Symptoms, D = Chemicals and Drugs, E = Analytical, Diagnostic and
# Therapeutic Techniques, A = Anatomy, B = Organisms, F01/F03/F04 = Behavior / Mental Disorders /
# Behavioral Disciplines, G = Phenomena and Processes, M = Named Groups.
TYPE_TREE_PREFIXES: dict[str, tuple[str, ...]] = {
    "DISEASE_OR_SYNDROME": ("C", "F03"),
    "SYMPTOM_OR_SIGN": ("C23", "F01", "G"),
    "DRUG_OR_CHEMICAL": ("D",),
    "INTERVENTION": ("E", "F04"),
    "TEST_OR_MEASUREMENT": ("E",),
    "ANATOMICAL_STRUCTURE": ("A",),
    "PATHOGEN": ("B",),
    "POPULATION": ("M",),
}

# (predicate a, predicate b, b reversed?) — the same pair under both is a potential contradiction.
# PREVENTION is (intervention → disease), HAS_RISK_FACTOR is (disease → factor): compared reversed.
EXCLUSIVE_PREDICATES: tuple[tuple[str, str, bool], ...] = (
    ("TREATMENT_CONTEXT", "CONTRAINDICATION", False),
    ("PREVENTION", "HAS_RISK_FACTOR", True),
)

_PUNCT_EDGES = re.compile(r"^[\W_]+|[\W_]+$", re.UNICODE)
_SPACES = re.compile(r"\s+")


def norm(text: str | None) -> str:
    """NFKC, case-folded, whitespace collapsed, punctuation stripped at both ends. Vietnamese diacritics
    are kept (they distinguish words); NFKC composes combining marks so both encodings compare equal."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).casefold()
    return _PUNCT_EDGES.sub("", _SPACES.sub(" ", t).strip())


def _pct(num: int, den: int) -> float | None:
    return round(100 * num / den, 2) if den else None


def _rate(num: int, den: int) -> dict[str, Any]:
    return {"n": den, "count": num, "pct": _pct(num, den)}


# --------------------------------------------------------------------------- inputs


@dataclass
class Layer:
    """One local layer in the KG fixture format (`local_layer.json` / `kg_after.json`)."""

    concepts: dict[str, dict[str, Any]]
    terms: dict[str, dict[str, Any]]
    descriptions: dict[str, dict[str, Any]]
    claims: dict[str, dict[str, Any]]
    relations: dict[tuple[str, str, str], dict[str, Any]]
    mesh_ids: frozenset[str] | None = None  # when the fixture carries `mesh_records`
    mesh_snapshot_id: str | None = None

    @classmethod
    def from_fixture(cls, data: dict[str, Any]) -> Layer:
        mesh = data.get("mesh_records")
        return cls(
            concepts={c["local_concept_id"]: c for c in data.get("local_concepts", [])},
            terms={t["term_id"]: t for t in data.get("lexical_terms", [])},
            descriptions={d["description_id"]: d for d in data.get("descriptions", [])},
            claims={c["claim_id"]: c for c in data.get("claims", [])},
            relations={(r["source"], r["relation"], r["target"]): r for r in data.get("concept_relations", [])},
            mesh_ids=frozenset(r["mesh_uri"] for r in mesh) if mesh else None,
            mesh_snapshot_id=data.get("mesh_snapshot_id"),
        )

    def section(self, name: str) -> dict[Any, dict[str, Any]]:
        return {"local_concepts": self.concepts, "lexical_terms": self.terms, "descriptions": self.descriptions,
                "claims": self.claims, "concept_relations": self.relations}[name]

    def size(self) -> dict[str, int]:
        return {s: len(self.section(s)) for s in SECTIONS}


@dataclass
class MeshTree:
    """What the metrics need from MeSH: the record IDs of the pinned snapshot, tree numbers, SCR headings."""

    ids: frozenset[str] | None = None
    trees: dict[str, tuple[str, ...]] = field(default_factory=dict)  # descriptor uri -> tree numbers
    mapped: dict[str, tuple[str, ...]] = field(default_factory=dict)  # SCR uri -> heading descriptor uris
    by_tree: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.by_tree:
            self.by_tree = {t: uri for uri, ts in self.trees.items() for t in ts}

    @property
    def has_hierarchy(self) -> bool:
        return bool(self.trees)

    def known(self, uri: str) -> bool | None:
        return None if self.ids is None else uri in self.ids

    def tree_numbers(self, uri: str) -> tuple[str, ...]:
        if uri in self.trees:
            return self.trees[uri]
        return tuple(sorted({t for h in self.mapped.get(uri, ()) for t in self.trees.get(h, ())}))

    def parents(self, uri: str) -> set[str]:
        out = {self.by_tree[t.rsplit(".", 1)[0]] for t in self.trees.get(uri, ())
               if "." in t and t.rsplit(".", 1)[0] in self.by_tree}
        out |= set(self.mapped.get(uri, ()))
        return out

    def entity_types(self, uri: str) -> set[str] | None:
        trees = self.tree_numbers(uri)
        if not trees:
            return None
        return {etype for etype, prefixes in TYPE_TREE_PREFIXES.items()
                if any(t.startswith(p) for t in trees for p in prefixes)}


def load_mesh_tree(descriptor_xml: str | Path, supplemental_xml: str | Path | None = None) -> MeshTree:
    """Stream the NLM XML and keep only UIs, tree numbers and SCR headings (a few hundred MB less than
    `load_nlm_xml`, which builds the full records with terms)."""
    from medevolve.mesh.snapshot import _iter_xml

    trees: dict[str, tuple[str, ...]] = {}
    for el in _iter_xml(Path(descriptor_xml), "DescriptorRecord"):
        ui = (el.findtext("DescriptorUI") or "").strip()
        if ui:
            trees[MESH_PREFIX + ui] = tuple(t.text.strip() for t in el.findall("TreeNumberList/TreeNumber") if t.text)
    mapped: dict[str, tuple[str, ...]] = {}
    if supplemental_xml:
        for el in _iter_xml(Path(supplemental_xml), "SupplementalRecord"):
            ui = (el.findtext("SupplementalRecordUI") or "").strip()
            if ui:
                mapped[MESH_PREFIX + ui] = tuple(sorted({
                    MESH_PREFIX + (d.text or "").strip().lstrip("*")
                    for d in el.findall("HeadingMappedToList/HeadingMappedTo/DescriptorReferredTo/DescriptorUI")
                    if (d.text or "").strip().lstrip("*").startswith("D")}))
    # Loaded without the SCR file, the IDs are the descriptors only: for a snapshot that has SCRs the
    # caller must drop them (`ids=None`), or every SCR reference would look unknown.
    return MeshTree(ids=frozenset(trees) | frozenset(mapped), trees=trees, mapped=mapped)


@dataclass
class Registry:
    relations: dict[str, dict[str, Any]]
    entity_types: frozenset[str]

    @classmethod
    def load(cls, relation_registry: str | Path, entity_registry: str | Path) -> Registry:
        rel = yaml.safe_load(Path(relation_registry).read_text(encoding="utf-8"))["relations"]
        ent = yaml.safe_load(Path(entity_registry).read_text(encoding="utf-8"))
        return cls(relations={name: {"direction": spec.get("direction", "DIRECTED"),
                                     "type_pairs": [tuple(p) for p in spec.get("type_pairs", [])]}
                              for name, spec in rel.items()},
                   entity_types=frozenset(ent.get("eligible_types", [])) | frozenset(ent.get("review_only_types", [])))

    def symmetric(self, predicate: str) -> bool:
        return self.relations.get(predicate, {}).get("direction") == "SYMMETRIC"

    def type_pair_allowed(self, predicate: str, subj: set[str], obj: set[str]) -> bool:
        pairs = self.relations.get(predicate, {}).get("type_pairs", [])
        if any(s in subj and o in obj for s, o in pairs):
            return True
        return self.symmetric(predicate) and any(s in obj and o in subj for s, o in pairs)


@dataclass
class EvidenceIndex:
    """Module 2 evidence spans of the run (stream.json) and the document text they point into."""

    spans: dict[str, dict[str, Any]]
    texts: dict[str, str]
    documents: dict[str, tuple[str, str]]  # document_version_id -> (document_id, source_id)

    @classmethod
    def from_stream(cls, stream: dict[str, Any]) -> EvidenceIndex:
        spans: dict[str, dict[str, Any]] = {}
        for ex in stream.get("extractions", []):
            for span in ex.get("evidence_spans", []):
                spans[span["evidence_id"]] = span
        texts = {r["record_id"]: r["text"] for r in stream.get("records", [])}
        docs = {r["record_id"]: (r.get("document_id") or r["record_id"], r.get("source_id") or "")
                for r in stream.get("records", [])}
        return cls(spans=spans, texts=texts, documents=docs)

    def anchored(self, evidence_id: str) -> bool | None:
        span = self.spans.get(evidence_id)
        if span is None:
            return None
        text = self.texts.get(span["document_version_id"])
        if text is None:
            return False
        b, e = span.get("start_char"), span.get("end_char")
        return isinstance(b, int) and isinstance(e, int) and 0 <= b < e <= len(text) and text[b:e] == span.get("quote")


def concept_evidence_from_changes(changes: Iterable[dict[str, Any]]) -> dict[str, set[str]]:
    """Node id -> evidence ids of the graph commits that created or modified that node (kg_changes.json)."""
    out: dict[str, set[str]] = defaultdict(set)
    for c in changes:
        if c.get("kind") != "APPLY":
            continue
        ev = {e["evidence_id"] for e in c.get("evidence", [])}
        for op in c.get("ops", []):
            if "node" in op:
                out[op["id"]] |= ev
    return out


# --------------------------------------------------------------------------- delta


@dataclass
class Delta:
    new: dict[str, list[Any]]  # section -> keys of records in G_T but not G_0
    corroborated: dict[str, list[Any]]  # section -> keys present in both, with evidence added
    changed: dict[str, list[Any]]  # section -> keys present in both, other fields changed
    removed: dict[str, list[Any]]  # section -> keys of G_0 no longer visible in G_T

    def size(self) -> int:
        return sum(len(v) for v in self.new.values())


_COMPARED = {"local_concepts": ("preferred_label", "status", "entity_type", "language"),
             "lexical_terms": ("surface", "denotes", "term_type"), "descriptions": ("text", "target"),
             "claims": ("subject", "predicate", "object", "polarity", "modality"), "concept_relations": ()}


def compute_delta(before: Layer, after: Layer) -> Delta:
    new, corr, changed, removed = {}, {}, {}, {}
    for s in SECTIONS:
        old, cur = before.section(s), after.section(s)
        new[s] = sorted(cur.keys() - old.keys())
        removed[s] = sorted(old.keys() - cur.keys())
        corr[s], changed[s] = [], []
        for k in sorted(cur.keys() & old.keys()):
            o, n = old[k], cur[k]
            if set(n.get("evidence_ids") or []) - set(o.get("evidence_ids") or []):
                corr[s].append(k)
            if any(o.get(f) != n.get(f) for f in _COMPARED[s]):
                changed[s].append(k)
    return Delta(new=new, corroborated=corr, changed=changed, removed=removed)


# --------------------------------------------------------------------------- content keys


def _label(layer: Layer, ref: str) -> str:
    c = layer.concepts.get(ref)
    return norm(c["preferred_label"]) if c else ref


def concept_key(c: dict[str, Any]) -> tuple[str, str]:
    return (c.get("language") or "", norm(c.get("preferred_label")))


def term_key(t: dict[str, Any]) -> tuple[str, str, tuple[str, ...]]:
    return (t.get("lang") or "", norm(t.get("surface")), tuple(sorted(t.get("denotes") or [])))


def description_key(d: dict[str, Any]) -> tuple[str, str]:
    return (d.get("target") or "", norm(d.get("text")))


def claim_key(c: dict[str, Any], registry: Registry) -> tuple[str, str, str, str]:
    s, o = c["subject"], c["object"]
    if registry.symmetric(c["predicate"]) and o < s:
        s, o = o, s
    return (s, c["predicate"], o, c.get("polarity") or "POSITIVE")


def claim_label_key(layer: Layer, c: dict[str, Any], registry: Registry) -> tuple[str, str, str, str]:
    s, o = _label(layer, c["subject"]), _label(layer, c["object"])
    if registry.symmetric(c["predicate"]) and o < s:
        s, o = o, s
    return (s, c["predicate"], o, c.get("polarity") or "POSITIVE")


def relation_key(key: tuple[str, str, str]) -> tuple[str, ...]:
    """BROADER/NARROWER as (child, parent); `a NARROWER b` = a is narrower than b. RELATED is unordered."""
    s, rel, t = key
    if rel == "NARROWER":
        return ("H", s, t)
    if rel == "BROADER":
        return ("H", t, s)
    return ("R", *sorted((s, t)))


def _keys(section: str, layer: Layer, k: Any, registry: Registry) -> Any:
    rec = layer.section(section)[k]
    if section == "local_concepts":
        return concept_key(rec)
    if section == "lexical_terms":
        return term_key(rec)
    if section == "descriptions":
        return description_key(rec)
    if section == "claims":
        return claim_key(rec, registry)
    return relation_key(k)


# --------------------------------------------------------------------------- novelty


def novelty(before: Layer, after: Layer, delta: Delta, registry: Registry) -> dict[str, Any]:
    """Share of Δ whose content G_0 does not already hold; a concept label that is a G_0 alias of the same
    language is not new knowledge either."""
    per: dict[str, Any] = {}
    examples: list[dict[str, Any]] = []
    g0_aliases = {(t.get("lang") or "", norm(t.get("surface"))) for t in before.terms.values()}
    total_new = total_novel = 0
    for s in SECTIONS:
        old_keys = {_keys(s, before, k, registry) for k in before.section(s)}
        novel = 0
        for k in delta.new[s]:
            key = _keys(s, after, k, registry)
            known = key in old_keys or (s == "local_concepts" and key in g0_aliases)
            novel += not known
            if known and len(examples) < EXAMPLES:
                examples.append({"section": s, "id": str(k), "key": [str(x) for x in (key if isinstance(key, tuple) else (key,))]})
        n_new, n0 = len(delta.new[s]), len(before.section(s))
        per[s] = {"G0": n0, "GT": len(after.section(s)), "new_records": n_new, "novel": novel,
                  "novelty_pct": _pct(novel, n_new), "growth_pct": _pct(n_new, n0),
                  "corroborated_G0_records": len(delta.corroborated[s]), "changed_G0_records": len(delta.changed[s]),
                  "removed_G0_records": len(delta.removed[s])}
        total_new += n_new
        total_novel += novel
    g0_total = sum(len(before.section(s)) for s in SECTIONS)
    return {"overall": {"new_records": total_new, "novel": total_novel, "novelty_pct": _pct(total_novel, total_new),
                        "growth_pct": _pct(total_new, g0_total),
                        "corroborated_G0_records": sum(len(v) for v in delta.corroborated.values())},
            "per_section": per, "examples_not_novel": examples}


# --------------------------------------------------------------------------- hierarchy graph


class Hierarchy:
    """child -> parents over the local BROADER/NARROWER edges of G_T plus the MeSH tree (when loaded)."""

    def __init__(self, layer: Layer, mesh: MeshTree):
        self.mesh = mesh
        self.local: dict[str, set[str]] = defaultdict(set)
        for k in layer.relations:
            rk = relation_key(k)
            if rk[0] == "H":
                self.local[rk[1]].add(rk[2])

    def parents(self, node: str) -> set[str]:
        out = set(self.local.get(node, ()))
        if node.startswith(MESH_PREFIX):
            out |= self.mesh.parents(node)
        return out

    def reaches(self, start: Iterable[str], goal: str, *, skip_edge: tuple[str, str] | None = None,
                limit: int = 200_000) -> bool:
        seen: set[str] = set()
        queue = deque(start)
        while queue and len(seen) < limit:
            n = queue.popleft()
            if n == goal:
                return True
            if n in seen:
                continue
            seen.add(n)
            for p in self.parents(n):
                if skip_edge is not None and (n, p) == skip_edge:
                    continue
                queue.append(p)
        return False


# --------------------------------------------------------------------------- redundancy


def _trigrams(label: str) -> set[str]:
    padded = f"  {label} "
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


def near_duplicate_concepts(after: Layer, new_ids: list[str], thresholds: tuple[float, ...]) -> dict[str, Any]:
    """Δ concepts whose label has character-trigram Jaccard ≥ τ with another concept of the same language
    (exact normalized matches excluded: counted as exact duplicates)."""
    grams: dict[str, set[str]] = {}
    labels: dict[str, str] = {}
    index: dict[tuple[str, str], list[str]] = defaultdict(list)
    for cid, c in after.concepts.items():
        lab = norm(c.get("preferred_label"))
        labels[cid] = lab
        grams[cid] = g = _trigrams(lab)
        for t in g:
            index[(c.get("language") or "", t)].append(cid)
    lo = min(thresholds) if thresholds else 1.0
    best: dict[str, tuple[float, str]] = {}
    for cid in new_ids:
        c = after.concepts[cid]
        g = grams[cid]
        lang = c.get("language") or ""
        overlap: Counter[str] = Counter()
        for t in g:
            overlap.update(index[(lang, t)])
        for other, inter in overlap.items():
            if other == cid or labels[other] == labels[cid]:
                continue
            union = len(g) + len(grams[other]) - inter
            j = inter / union if union else 0.0
            if j >= lo and j > best.get(cid, (0.0, ""))[0]:
                best[cid] = (j, other)
    out: dict[str, Any] = {}
    for tau in thresholds:
        hits = [cid for cid, (j, _) in best.items() if j >= tau]
        out[f"jaccard>={tau}"] = {**_rate(len(hits), len(new_ids)), "examples": [
            {"concept": after.concepts[cid]["preferred_label"], "near": after.concepts[best[cid][1]]["preferred_label"],
             "jaccard": round(best[cid][0], 3), "same_entity_type":
                 after.concepts[cid].get("entity_type") == after.concepts[best[cid][1]].get("entity_type")}
            for cid in sorted(hits, key=lambda x: -best[x][0])[:EXAMPLES]]}
    return out


def redundancy(after: Layer, delta: Delta, registry: Registry, hierarchy: Hierarchy,
               thresholds: tuple[float, ...] = NEAR_DUPLICATE_THRESHOLDS) -> dict[str, Any]:
    per: dict[str, Any] = {}
    redundant_ids: dict[str, set[Any]] = {s: set() for s in SECTIONS}
    examples: list[dict[str, Any]] = []
    for s in SECTIONS:
        counts = Counter(_keys(s, after, k, registry) for k in after.section(s))
        dup = [k for k in delta.new[s] if counts[_keys(s, after, k, registry)] > 1]
        redundant_ids[s] |= set(dup)
        per[s] = {"exact_duplicate": _rate(len(dup), len(delta.new[s]))}
        if s == "claims":
            # The claim key is the triple (s, p, o, polarity); say how many also repeat modality + qualifiers.
            def full(c: dict[str, Any]) -> tuple[Any, ...]:
                return (*claim_key(c, registry), c.get("modality"), repr(c.get("qualifiers") or None))
            full_counts = Counter(full(c) for c in after.claims.values())
            same = sum(1 for k in dup if full_counts[full(after.claims[k])] > 1)
            per[s] = {"same_triple": _rate(len(dup), len(delta.new[s])),
                      "same_triple_and_modality_qualifiers": _rate(same, len(delta.new[s]))}
        examples += [{"section": s, "id": str(k), "kind": "exact_duplicate"} for k in dup[:5]]

    # A new concept whose label is an alias (lexical term) of another concept of the same language.
    alias_of: dict[tuple[str, str], set[str]] = defaultdict(set)
    for t in after.terms.values():
        for d in t.get("denotes") or []:
            alias_of[(t.get("lang") or "", norm(t.get("surface")))].add(d)
    alias_dup = [cid for cid in delta.new["local_concepts"]
                 if alias_of.get(concept_key(after.concepts[cid]), set()) - {cid}]
    redundant_ids["local_concepts"] |= set(alias_dup)
    per["local_concepts"]["label_is_alias_of_other_concept"] = _rate(len(alias_dup), len(delta.new["local_concepts"]))
    examples += [{"section": "local_concepts", "id": c, "kind": "label_is_alias_of_other_concept",
                  "label": after.concepts[c]["preferred_label"],
                  "other": sorted(alias_of[concept_key(after.concepts[c])] - {c})[:3]} for c in alias_dup[:5]]

    # Claims that repeat another claim once endpoints are compared by label (duplicate concepts behind them).
    label_counts = Counter(claim_label_key(after, c, registry) for c in after.claims.values())
    by_label = [k for k in delta.new["claims"] if label_counts[claim_label_key(after, after.claims[k], registry)] > 1
                and k not in redundant_ids["claims"]]
    redundant_ids["claims"] |= set(by_label)
    per["claims"]["duplicate_by_endpoint_labels"] = _rate(len(by_label), len(delta.new["claims"]))

    # Hierarchy edges already implied by another path (transitive redundancy), local + MeSH tree.
    implied = []
    for k in delta.new["concept_relations"]:
        rk = relation_key(k)
        if rk[0] == "H" and hierarchy.reaches(hierarchy.parents(rk[1]) - {rk[2]}, rk[2]):
            implied.append(k)
    redundant_ids["concept_relations"] |= set(implied)
    per["concept_relations"]["implied_by_other_path"] = {
        **_rate(len(implied), len(delta.new["concept_relations"])),
        "mesh_tree_used": hierarchy.mesh.has_hierarchy}
    examples += [{"section": "concept_relations", "id": "|".join(k), "kind": "implied_by_other_path",
                  "source": _label(after, k[0]), "target": _label(after, k[2])} for k in implied[:5]]

    near = near_duplicate_concepts(after, delta.new["local_concepts"], thresholds)
    total = delta.size()
    n_red = sum(len(v) for v in redundant_ids.values())
    return {"overall": {**_rate(n_red, total),
                        "note": "exact / alias / label-level / implied-hierarchy duplicates; near-duplicates apart"},
            "per_section": {s: {**v, "redundant": _rate(len(redundant_ids[s]), len(delta.new[s]))}
                            for s, v in per.items()},
            "near_duplicate_concepts": near, "examples": examples}


# --------------------------------------------------------------------------- ontology conformance


def _endpoint_types(after: Layer, mesh: MeshTree, ref: str) -> tuple[set[str] | None, str]:
    if ref.startswith(LOCAL_PREFIX):
        c = after.concepts.get(ref)
        return ({c["entity_type"]} if c and c.get("entity_type") else None), "local"
    if ref.startswith(MESH_PREFIX):
        return mesh.entity_types(ref), "mesh"
    return None, "other"


def _ref_ok(after: Layer, mesh_ids: frozenset[str] | None, ref: str) -> bool | None:
    if ref.startswith(LOCAL_PREFIX):
        return ref in after.concepts
    if ref.startswith(MESH_PREFIX):
        return None if mesh_ids is None else ref in mesh_ids
    return False


def ontology_conformance(after: Layer, delta: Delta, registry: Registry, mesh: MeshTree) -> dict[str, Any]:
    mesh_ids = mesh.ids if mesh.ids is not None else after.mesh_ids
    checks: dict[str, Counter[str]] = defaultdict(Counter)  # check -> {pass, fail, unverifiable}
    failing: dict[str, set[Any]] = {s: set() for s in SECTIONS}
    examples: list[dict[str, Any]] = []

    def check(name: str, section: str, key: Any, ok: bool | None, **info: Any) -> None:
        checks[name]["unverifiable" if ok is None else "pass" if ok else "fail"] += 1
        if ok is False:
            failing[section].add(key)
            if sum(1 for e in examples if e["check"] == name) < 5:
                examples.append({"check": name, "section": section, "id": str(key), **info})

    def lang_of(ref: str) -> str | None:
        c = after.concepts.get(ref)
        return c.get("language") if c else None

    for cid in delta.new["local_concepts"]:
        c = after.concepts[cid]
        check("concept.entity_type_in_registry", "local_concepts", cid, c.get("entity_type") in registry.entity_types,
              value=c.get("entity_type"))
        check("concept.language_vi_zh", "local_concepts", cid, c.get("language") in LOCAL_LANGUAGES, value=c.get("language"))
        check("concept.status_known", "local_concepts", cid, c.get("status") in CONCEPT_STATUSES, value=c.get("status"))

    for tid in delta.new["lexical_terms"]:
        t = after.terms[tid]
        check("term.term_type_known", "lexical_terms", tid, t.get("term_type") in TERM_TYPES, value=t.get("term_type"))
        check("term.language_vi_zh", "lexical_terms", tid, t.get("lang") in LOCAL_LANGUAGES, value=t.get("lang"))
        for d in t.get("denotes") or []:
            check("term.target_exists", "lexical_terms", tid, _ref_ok(after, mesh_ids, d), target=d)
            if d.startswith(LOCAL_PREFIX) and d in after.concepts:
                check("term.language_scope", "lexical_terms", tid, lang_of(d) == t.get("lang"),
                      term_lang=t.get("lang"), concept_lang=lang_of(d))

    for did in delta.new["descriptions"]:
        d = after.descriptions[did]
        check("description.type_known", "descriptions", did, d.get("description_type") in DESCRIPTION_TYPES,
              value=d.get("description_type"))
        check("description.target_exists", "descriptions", did, _ref_ok(after, mesh_ids, d["target"]), target=d["target"])
        if d["target"] in after.concepts:
            check("description.language_scope", "descriptions", did, lang_of(d["target"]) == d.get("lang"))

    type_rows: dict[str, Counter[str]] = defaultdict(Counter)  # endpoint kind -> pass/fail/unverifiable
    for clid in delta.new["claims"]:
        c = after.claims[clid]
        pred = c["predicate"]
        check("claim.predicate_in_registry", "claims", clid, pred in registry.relations, value=pred)
        check("claim.polarity_known", "claims", clid, c.get("polarity") in POLARITIES, value=c.get("polarity"))
        for end in ("subject", "object"):
            check("claim.endpoint_exists", "claims", clid, _ref_ok(after, mesh_ids, c[end]), endpoint=c[end])
            if c[end] in after.concepts:
                check("claim.language_scope", "claims", clid, lang_of(c[end]) == c.get("lang"),
                      claim_lang=c.get("lang"), concept_lang=lang_of(c[end]))
        st, sk = _endpoint_types(after, mesh, c["subject"])
        ot, ok_ = _endpoint_types(after, mesh, c["object"])
        kind = "local-local" if sk == ok_ == "local" else "with-mesh"
        ok = None if (st is None or ot is None or pred not in registry.relations) else \
            registry.type_pair_allowed(pred, st, ot)
        type_rows[kind]["unverifiable" if ok is None else "pass" if ok else "fail"] += 1
        check(f"claim.domain_range[{kind}]", "claims", clid, ok, predicate=pred,
              subject=after.concepts.get(c["subject"], {}).get("preferred_label", c["subject"]), subject_types=sorted(st or []),
              object=after.concepts.get(c["object"], {}).get("preferred_label", c["object"]), object_types=sorted(ot or []))

    for k in delta.new["concept_relations"]:
        s, rel, t = k
        check("relation.type_known", "concept_relations", k, rel in TYPED_RELATIONS, value=rel)
        check("relation.source_local", "concept_relations", k, s.startswith(LOCAL_PREFIX) and s in after.concepts)
        check("relation.target_exists", "concept_relations", k, _ref_ok(after, mesh_ids, t), target=t)
        if s in after.concepts and t in after.concepts:
            check("relation.language_scope", "concept_relations", k, lang_of(s) == lang_of(t) and lang_of(s) in LOCAL_LANGUAGES,
                  source_lang=lang_of(s), target_lang=lang_of(t))

    def summary(c: Counter[str]) -> dict[str, Any]:
        verified = c["pass"] + c["fail"]
        return {"pass": c["pass"], "fail": c["fail"], "unverifiable": c["unverifiable"], "pass_pct": _pct(c["pass"], verified)}

    total = delta.size()
    n_fail = sum(len(v) for v in failing.values())
    dr_all = type_rows["local-local"] + type_rows["with-mesh"]
    return {
        "overall": {**_rate(total - n_fail, total), "note": "Δ records passing every verifiable check"},
        "domain_range": {"local-local": summary(type_rows["local-local"]), "with-mesh (heuristic tree map)":
                         summary(type_rows["with-mesh"]), "all": summary(dr_all),
                         "mesh_tree_loaded": mesh.has_hierarchy},
        "per_section": {s: _rate(len(delta.new[s]) - len(failing[s]), len(delta.new[s])) for s in SECTIONS},
        "checks": {name: summary(c) for name, c in sorted(checks.items())},
        "mesh_ids_checked": mesh_ids is not None,
        "examples": examples,
    }


# --------------------------------------------------------------------------- consistency


def consistency(after: Layer, delta: Delta, registry: Registry, hierarchy: Hierarchy) -> dict[str, Any]:
    """Structural contradictions involving at least one Δ record."""
    issues: dict[str, list[dict[str, Any]]] = defaultdict(list)
    bad: dict[str, set[Any]] = {s: set() for s in ("claims", "concept_relations", "lexical_terms")}
    new_claims = set(delta.new["claims"])

    # Polarity contradiction: the same (subject, predicate, object) asserted and negated.
    by_spo: dict[tuple[str, str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for clid, c in after.claims.items():
        s, p, o, pol = claim_key(c, registry)
        by_spo[(s, p, o)][pol].append(clid)
    for spo, pols in by_spo.items():
        if len(pols) > 1:
            ids = [i for v in pols.values() for i in v]
            hit = [i for i in ids if i in new_claims]
            if hit:
                bad["claims"] |= set(hit)
                issues["polarity_contradiction"].append({"subject": _label(after, spo[0]), "predicate": spo[1],
                                                         "object": _label(after, spo[2]), "claims": ids[:6]})

    # Mutually exclusive predicates on one pair (potential contradictions, for review).
    pos_pairs: dict[str, dict[tuple[str, str], list[str]]] = defaultdict(lambda: defaultdict(list))
    for clid, c in after.claims.items():
        if c.get("polarity", "POSITIVE") == "POSITIVE":
            pos_pairs[c["predicate"]][(c["subject"], c["object"])].append(clid)
    for a, b, reverse in EXCLUSIVE_PREDICATES:
        for (s, o), ids_a in pos_pairs.get(a, {}).items():
            ids_b = pos_pairs.get(b, {}).get((o, s) if reverse else (s, o), [])
            hit = [i for i in ids_a + ids_b if i in new_claims]
            if ids_b and hit:
                bad["claims"] |= set(hit)
                issues["exclusive_predicates"].append({"pair": f"{a} vs {b}", "subject": _label(after, s),
                                                       "object": _label(after, o), "claims": (ids_a + ids_b)[:6]})

    # Self loops.
    for clid in delta.new["claims"]:
        c = after.claims[clid]
        if c["subject"] == c["object"]:
            bad["claims"].add(clid)
            issues["self_loop"].append({"claim": clid, "concept": _label(after, c["subject"])})
    for k in delta.new["concept_relations"]:
        if k[0] == k[2]:
            bad["concept_relations"].add(k)
            issues["self_loop"].append({"relation": "|".join(k)})

    # BROADER/NARROWER contradictions and hierarchy cycles (local + MeSH tree).
    hier = {k: relation_key(k) for k in after.relations}
    edges: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
    for k, rk in hier.items():
        if rk[0] == "H":
            edges[(rk[1], rk[2])].append(k)
    for k in delta.new["concept_relations"]:
        rk = hier[k]
        if rk[0] != "H":
            continue
        child, parent = rk[1], rk[2]
        if (parent, child) in edges:
            bad["concept_relations"].add(k)
            issues["broader_narrower_contradiction"].append({"a": _label(after, child), "b": _label(after, parent),
                                                             "relations": ["|".join(x) for x in edges[(parent, child)] + [k]]})
        elif hierarchy.reaches(hierarchy.parents(parent), child):
            bad["concept_relations"].add(k)
            issues["hierarchy_cycle"].append({"child": _label(after, child), "parent": _label(after, parent),
                                              "relation": "|".join(k)})

    # A new alias whose surface also denotes another concept of the same language (homonym or duplicate).
    surface_targets: dict[tuple[str, str], set[str]] = defaultdict(set)
    for t in after.terms.values():
        for d in t.get("denotes") or []:
            surface_targets[(t.get("lang") or "", norm(t.get("surface")))].add(d)
    for tid in delta.new["lexical_terms"]:
        t = after.terms[tid]
        targets = surface_targets[(t.get("lang") or "", norm(t.get("surface")))]
        if len(targets) > 1:
            bad["lexical_terms"].add(tid)
            if len(issues["alias_denotes_several_concepts"]) < 200:
                issues["alias_denotes_several_concepts"].append(
                    {"surface": t.get("surface"), "targets": [_label(after, x) for x in sorted(targets)][:5]})

    checked = sum(len(delta.new[s]) for s in bad)
    n_bad = sum(len(v) for v in bad.values())
    hard = ("polarity_contradiction", "broader_narrower_contradiction", "hierarchy_cycle", "self_loop")
    return {
        "overall": {**_rate(checked - n_bad, checked), "note": "Δ claims, typed relations and aliases with no structural conflict"},
        "per_section": {s: _rate(len(delta.new[s]) - len(v), len(delta.new[s])) for s, v in bad.items()},
        "issue_counts": {k: len(v) for k, v in sorted(issues.items())},
        "hard_contradictions": sum(len(issues.get(name, [])) for name in hard),
        "mesh_tree_used": hierarchy.mesh.has_hierarchy,
        "examples": {k: v[:EXAMPLES] for k, v in sorted(issues.items())},
    }


# --------------------------------------------------------------------------- evidence support


def _content_text(section: str, layer: Layer, key: Any) -> str | None:
    rec = layer.section(section)[key]
    return {"local_concepts": rec.get("preferred_label"), "lexical_terms": rec.get("surface"),
            "descriptions": rec.get("text")}.get(section)


def evidence_support(after: Layer, delta: Delta, evidence: EvidenceIndex,
                     node_evidence: dict[str, set[str]] | None = None) -> dict[str, Any]:
    node_evidence = node_evidence or {}
    term_evidence: dict[str, set[str]] = defaultdict(set)
    for t in after.terms.values():
        for d in t.get("denotes") or []:
            term_evidence[d] |= set(t.get("evidence_ids") or [])

    def ids_of(section: str, key: Any) -> set[str]:
        rec = after.section(section)[key]
        ids = set(rec.get("evidence_ids") or [])
        if section == "local_concepts":
            ids |= node_evidence.get(key, set()) | term_evidence.get(key, set())
        elif isinstance(key, str):
            ids |= node_evidence.get(key, set())
        return ids

    per: dict[str, Any] = {}
    docs_hist: Counter[int] = Counter()
    totals = Counter()
    examples: list[dict[str, Any]] = []
    for s in SECTIONS:
        c = Counter()
        for key in delta.new[s]:
            ids = ids_of(s, key)
            c["n"] += 1
            if not ids:
                if len(examples) < EXAMPLES:
                    examples.append({"section": s, "id": str(key), "issue": "no_evidence"})
                continue
            c["has_evidence"] += 1
            spans = [evidence.spans[e] for e in ids if e in evidence.spans]
            if len(spans) == len(ids):
                c["all_resolved"] += 1
            anchored = [sp for sp in spans if evidence.anchored(sp["evidence_id"])]
            if anchored:
                c["anchored"] += 1
            if spans and len(anchored) == len(spans):
                c["all_resolved_spans_anchored"] += 1
            elif spans and len(examples) < EXAMPLES:
                examples.append({"section": s, "id": str(key), "issue": "span_does_not_match_text"})
            text = _content_text(s, after, key)
            if text is not None and anchored:
                c["content_checked"] += 1
                quotes = " ".join(norm(sp.get("quote")) for sp in anchored)
                if norm(text) and norm(text) in quotes:
                    c["content_in_quote"] += 1
            docs = {evidence.documents.get(sp["document_version_id"], (sp["document_version_id"], ""))[0] for sp in anchored}
            sources = {evidence.documents.get(sp["document_version_id"], ("", ""))[1] for sp in anchored}
            if s == "claims" and anchored:
                c["claims_checked"] += 1
                c["claim_single_document"] += len({sp["document_version_id"] for sp in anchored}) == 1
            docs_hist[len(docs)] += 1
            c["docs>=2"] += len(docs) >= 2
            c["sources>=2"] += len(sources) >= 2
        per[s] = {
            "n": c["n"],
            "has_evidence_pct": _pct(c["has_evidence"], c["n"]),
            "all_evidence_resolved_pct": _pct(c["all_resolved"], c["n"]),
            "anchored_pct": _pct(c["anchored"], c["n"]),
            "all_spans_anchored_pct": _pct(c["all_resolved_spans_anchored"], c["n"]),
            "content_in_quote_pct": _pct(c["content_in_quote"], c["content_checked"]) if c["content_checked"] else None,
            "independent_documents>=2_pct": _pct(c["docs>=2"], c["n"]),
            "independent_sources>=2_pct": _pct(c["sources>=2"], c["n"]),
            **({"evidence_in_one_document_pct": _pct(c["claim_single_document"], c["claims_checked"])} if s == "claims" else {}),
        }
        totals.update(c)
    n = totals["n"]
    return {
        "overall": {"n": n, "has_evidence_pct": _pct(totals["has_evidence"], n),
                    "anchored_pct": _pct(totals["anchored"], n),
                    "all_spans_anchored_pct": _pct(totals["all_resolved_spans_anchored"], n),
                    "content_in_quote_pct": _pct(totals["content_in_quote"], totals["content_checked"]),
                    "independent_documents>=2_pct": _pct(totals["docs>=2"], n),
                    "independent_sources>=2_pct": _pct(totals["sources>=2"], n),
                    "note": "anchored = ≥1 cited span whose offsets re-verify against the document text"},
        "per_section": per,
        "documents_per_record": {str(k): v for k, v in sorted(docs_hist.items())},
        "corroborated_G0_records": sum(len(v) for v in delta.corroborated.values()),
        "examples": examples,
    }


# --------------------------------------------------------------------------- inter-annotator agreement


def cohen_kappa_binary(a: list[bool], b: list[bool]) -> float | None:
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return round((po - pe) / (1 - pe), 4) if pe < 1 else None


def gwet_ac1_binary(a: list[bool], b: list[bool]) -> float | None:
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pi = (sum(a) + sum(b)) / (2 * n)
    pe = 2 * pi * (1 - pi)
    return round((po - pe) / (1 - pe), 4) if pe < 1 else None


def weighted_kappa(a: list[int], b: list[int], k: int = 4) -> float | None:
    """Quadratic-weighted Cohen κ on an ordinal 0..k-1 scale."""
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    obs = Counter(zip(a, b, strict=True))
    ma, mb = Counter(a), Counter(b)
    w = lambda i, j: (i - j) ** 2 / (k - 1) ** 2  # noqa: E731
    do = sum(w(i, j) * obs[(i, j)] for i in range(k) for j in range(k)) / n
    de = sum(w(i, j) * ma[i] * mb[j] for i in range(k) for j in range(k)) / (n * n)
    return round(1 - do / de, 4) if de else None


def fleiss_kappa(rows: list[list[bool]]) -> float | None:
    """Fleiss κ for binary labels, every item rated by the same number of raters."""
    if not rows or len({len(r) for r in rows}) != 1 or len(rows[0]) < 2:
        return None
    m = len(rows[0])
    n = len(rows)
    p_items, pos = [], 0
    for r in rows:
        y = sum(r)
        pos += y
        p_items.append((y * (y - 1) + (m - y) * (m - y - 1)) / (m * (m - 1)))
    p_bar = sum(p_items) / n
    p1 = pos / (n * m)
    pe = p1 ** 2 + (1 - p1) ** 2
    return round((p_bar - pe) / (1 - pe), 4) if pe < 1 else None


def annotator_agreement(raters: dict[str, dict[str, Any]], valid_threshold: int = 2) -> dict[str, Any]:
    """`raters`: rater -> triple id -> judgement (`TripleJudgement` or dict with `status`, `score`)."""
    def scores(rows: dict[str, Any]) -> dict[str, int]:
        out = {}
        for tid, j in rows.items():
            status = j.status if hasattr(j, "status") else j.get("status")
            score = j.score if hasattr(j, "score") else j.get("score")
            if status == "OK" and score is not None:
                out[tid] = int(score)
        return out

    sc = {r: scores(rows) for r, rows in sorted(raters.items())}
    pairs = []
    for a, b in combinations(sorted(sc), 2):
        ids = sorted(sc[a].keys() & sc[b].keys())
        va = [sc[a][i] >= valid_threshold for i in ids]
        vb = [sc[b][i] >= valid_threshold for i in ids]
        pairs.append({"a": a, "b": b, "n": len(ids),
                      "agreement_pct": _pct(sum(x == y for x, y in zip(va, vb, strict=True)), len(ids)),
                      "cohen_kappa": cohen_kappa_binary(va, vb), "gwet_ac1": gwet_ac1_binary(va, vb),
                      "weighted_kappa_0_3": weighted_kappa([sc[a][i] for i in ids], [sc[b][i] for i in ids])})
    common = sorted(set.intersection(*(set(v) for v in sc.values()))) if len(sc) >= 2 else []
    rows = [[sc[r][i] >= valid_threshold for r in sc] for i in common]
    return {"raters": {r: len(v) for r, v in sc.items()}, "valid_threshold": valid_threshold, "pairwise": pairs,
            "all_raters": {"n": len(common), "fleiss_kappa": fleiss_kappa(rows),
                           "all_agree_pct": _pct(sum(len(set(r)) == 1 for r in rows), len(rows))}}


# --------------------------------------------------------------------------- report


def evaluate(before: Layer, after: Layer, *, registry: Registry, mesh: MeshTree | None = None,
             evidence: EvidenceIndex | None = None, node_evidence: dict[str, set[str]] | None = None,
             raters: dict[str, dict[str, Any]] | None = None,
             thresholds: tuple[float, ...] = NEAR_DUPLICATE_THRESHOLDS) -> dict[str, Any]:
    mesh = mesh or MeshTree()
    delta = compute_delta(before, after)
    hierarchy = Hierarchy(after, mesh)
    report: dict[str, Any] = {
        "scope": "Δ = local records of G_T absent from G_0",
        "G0": before.size(), "GT": after.size(), "delta": {s: len(v) for s, v in delta.new.items()},
        "mesh": {"snapshot": after.mesh_snapshot_id, "tree_loaded": mesh.has_hierarchy,
                 "ids_checked": (mesh.ids if mesh.ids is not None else after.mesh_ids) is not None},
        "novelty": novelty(before, after, delta, registry),
        "redundancy": redundancy(after, delta, registry, hierarchy, thresholds),
        "ontology_conformance": ontology_conformance(after, delta, registry, mesh),
        "consistency": consistency(after, delta, registry, hierarchy),
    }
    if evidence is not None:
        report["evidence_support"] = evidence_support(after, delta, evidence, node_evidence)
    if raters:
        report["inter_annotator_agreement"] = annotator_agreement(raters)
    return report


def headline(report: dict[str, Any]) -> dict[str, float | None]:
    out = {
        "Novelty (%)": report["novelty"]["overall"]["novelty_pct"],
        "Redundancy (%)": report["redundancy"]["overall"]["pct"],
        "Ontology conformance (%)": report["ontology_conformance"]["overall"]["pct"],
        "Domain/range conformance (%)": report["ontology_conformance"]["domain_range"]["all"]["pass_pct"],
        "Consistency, structural (%)": report["consistency"]["overall"]["pct"],
    }
    if "evidence_support" in report:
        ev = report["evidence_support"]["overall"]
        out["Evidence support, anchored (%)"] = ev["anchored_pct"]
        out["Evidence from ≥2 documents (%)"] = ev["independent_documents>=2_pct"]
    if "inter_annotator_agreement" in report:
        out["Fleiss κ (validity)"] = report["inter_annotator_agreement"]["all_raters"]["fleiss_kappa"]
    return out


def render_markdown(report: dict[str, Any], *, title: str = "KG update quality — rule-based metrics (no LLM)") -> str:
    def f(x: Any) -> str:
        return "—" if x is None else (f"{x:.2f}" if isinstance(x, float) else str(x))

    lines = [f"# {title}", "", f"Scope: {report['scope']}. MeSH snapshot `{report['mesh']['snapshot']}`, "
             f"tree loaded: {report['mesh']['tree_loaded']}, MeSH IDs checked: {report['mesh']['ids_checked']}.", "",
             "## Headline", "", "| metric | value |", "|---|---:|"]
    lines += [f"| {k} | {f(v)} |" for k, v in headline(report).items()]
    lines += ["", "## Size", "", "| section | G_0 | G_T | Δ new |", "|---|---:|---:|---:|"]
    lines += [f"| {s} | {report['G0'][s]} | {report['GT'][s]} | {report['delta'][s]} |" for s in SECTIONS]

    nov = report["novelty"]
    lines += ["", "## Novelty", "", "| section | Δ new | novel | novelty % | growth % vs G_0 | G_0 corroborated | G_0 changed | G_0 removed |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for s, v in nov["per_section"].items():
        lines.append(f"| {s} | {v['new_records']} | {v['novel']} | {f(v['novelty_pct'])} | {f(v['growth_pct'])} | "
                     f"{v['corroborated_G0_records']} | {v['changed_G0_records']} | {v['removed_G0_records']} |")

    red = report["redundancy"]
    lines += ["", "## Redundancy", "", f"Overall: {red['overall']['count']} / {red['overall']['n']} Δ records "
              f"({f(red['overall']['pct'])} %).", "", "| section | check | count | n | % |", "|---|---|---:|---:|---:|"]
    for s, checks in red["per_section"].items():
        for name, r in checks.items():
            lines.append(f"| {s} | {name} | {r['count']} | {r['n']} | {f(r['pct'])} |")
    for tau, r in red["near_duplicate_concepts"].items():
        lines.append(f"| local_concepts | near duplicate ({tau}) | {r['count']} | {r['n']} | {f(r['pct'])} |")

    onto = report["ontology_conformance"]
    lines += ["", "## Ontology conformance", "", f"Δ records passing every verifiable check: "
              f"{onto['overall']['count']} / {onto['overall']['n']} ({f(onto['overall']['pct'])} %).", "",
              "| check | pass | fail | unverifiable | pass % |", "|---|---:|---:|---:|---:|"]
    for name, r in onto["checks"].items():
        lines.append(f"| {name} | {r['pass']} | {r['fail']} | {r['unverifiable']} | {f(r['pass_pct'])} |")
    lines += ["", "Domain/range (relation registry `type_pairs`):", ""]
    for kind, r in onto["domain_range"].items():
        if isinstance(r, dict):
            lines.append(f"- {kind}: {r['pass']} pass, {r['fail']} fail, {r['unverifiable']} unverifiable → {f(r['pass_pct'])} %")

    con = report["consistency"]
    lines += ["", "## Consistency (structural)", "", f"Δ claims / relations / aliases without conflict: "
              f"{con['overall']['count']} / {con['overall']['n']} ({f(con['overall']['pct'])} %); "
              f"hard contradictions: {con['hard_contradictions']}.", "", "| issue | count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in con["issue_counts"].items()] or ["| — | 0 |"]

    if "evidence_support" in report:
        ev = report["evidence_support"]
        lines += ["", "## Evidence support", "", "| section | n | has evidence % | all resolved % | anchored % | "
                  "all spans anchored % | content in quote % | ≥2 documents % | ≥2 sources % |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for s, v in ev["per_section"].items():
            lines.append(f"| {s} | {v['n']} | {f(v['has_evidence_pct'])} | {f(v['all_evidence_resolved_pct'])} | "
                         f"{f(v['anchored_pct'])} | {f(v['all_spans_anchored_pct'])} | {f(v['content_in_quote_pct'])} | "
                         f"{f(v['independent_documents>=2_pct'])} | {f(v['independent_sources>=2_pct'])} |")
        lines += ["", f"Documents per Δ record: {ev['documents_per_record']}; G_0 records corroborated: "
                  f"{ev['corroborated_G0_records']}."]

    if "inter_annotator_agreement" in report:
        iaa = report["inter_annotator_agreement"]
        lines += ["", "## Inter-annotator agreement (existing judge labels)", "",
                  f"Valid = score ≥ {iaa['valid_threshold']}. Raters: {iaa['raters']}.", "",
                  "| a | b | n | agreement % | Cohen κ | Gwet AC1 | weighted κ (0–3) |", "|---|---|---:|---:|---:|---:|---:|"]
        for p in iaa["pairwise"]:
            lines.append(f"| {p['a']} | {p['b']} | {p['n']} | {f(p['agreement_pct'])} | {f(p['cohen_kappa'])} | "
                         f"{f(p['gwet_ac1'])} | {f(p['weighted_kappa_0_3'])} |")
        a = iaa["all_raters"]
        lines += ["", f"All raters on {a['n']} common triples: Fleiss κ {f(a['fleiss_kappa'])}, all agree {f(a['all_agree_pct'])} %."]
    return "\n".join(lines) + "\n"
