"""The KGs as triples in KGGen's "subject relation object." form: G_0 / G_T (MeSH + local layer) and each
article's own Module 2 output.

Projection: claim `s PRED o` (NEGATIVE -> NOT_PRED), description `c HAS_<TYPE> text`, alias
`c ALSO_CALLED alias`, concept relation `c NARROWER_THAN / BROADER_THAN / RELATED_TO t`; MeSH tree parent
`child NARROWER_THAN parent`, SCR `scr MAPPED_TO_HEADING d`, `d HAS_SCOPE_NOTE note`, `d ALSO_CALLED term`.
Description texts and alias surfaces are nodes of their own.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from kg_eval.claims.triples import extract_triples, relation_label
from medevolve.domain.hashing import sha256_hex


@dataclass(frozen=True)
class KGTriple:
    subject_id: str
    subject: str
    relation: str
    object_id: str
    object: str

    @property
    def key(self) -> str:
        return f"{self.subject_id}|{self.relation}|{self.object_id}"

    @property
    def text(self) -> str:
        """KGGen's serialization: f"{node} {rel} {neighbor}." (no second period after a text that ends one)."""
        text = f"{self.subject} {self.relation} {self.object}"
        return text if text.endswith((".", "!", "?", "。")) else text + "."


CONCEPT_RELATION_NAMES = {"NARROWER": "NARROWER_THAN", "BROADER": "BROADER_THAN", "RELATED": "RELATED_TO"}
MESH_CONCEPT_RELATION_NAMES = {"NRW": "NARROWER_THAN", "BRD": "BROADER_THAN", "REL": "RELATED_TO"}


def short_hash(text: str) -> str:
    return sha256_hex(text)[:16]


def one_line(text: str) -> str:
    return " ".join(str(text).split())


def text_node_id(text: str) -> str:
    return "text:" + short_hash(one_line(text))


def term_node_id(surface: str) -> str:
    return "term:" + one_line(surface).casefold()


def article_node_id(surface: str) -> str:
    """KGGen's nodes are entity strings: mentions with the same surface are one node."""
    return "m2:" + one_line(surface).casefold()


# --------------------------------------------------------------------------- G_0 / G_T


def local_layer_triples(layer: dict[str, Any], mesh_label: Callable[[str], str | None]) -> tuple[list[KGTriple], Counter]:
    """The local layer (KG fixture format, `local_layer.json`) as triples. Concepts are named by their preferred
    label, MeSH records by theirs."""
    labels = {c["local_concept_id"]: c["preferred_label"] for c in layer.get("local_concepts", [])}
    unknown: Counter = Counter()

    def label(node_id: str) -> str:
        if node_id in labels:
            return labels[node_id]
        found = mesh_label(node_id)
        if found is None:
            unknown[node_id.split(":")[0]] += 1
            return node_id
        return found

    out: list[KGTriple] = []
    counts: Counter = Counter()
    for c in layer.get("claims", []):
        out.append(KGTriple(c["subject"], label(c["subject"]), relation_label(c["predicate"], c.get("polarity", "POSITIVE")),
                            c["object"], label(c["object"])))
        counts["claim"] += 1
    for d in layer.get("descriptions", []):
        text = one_line(d["text"])
        out.append(KGTriple(d["target"], label(d["target"]), f"HAS_{d.get('description_type') or 'DESCRIPTION'}",
                            text_node_id(text), text))
        counts["description"] += 1
    for t in layer.get("lexical_terms", []):
        for target in t.get("denotes", []):
            out.append(KGTriple(target, label(target), "ALSO_CALLED", term_node_id(t["surface"]), one_line(t["surface"])))
            counts["lexical_term"] += 1
    for r in layer.get("concept_relations", []):
        out.append(KGTriple(r["source"], label(r["source"]), CONCEPT_RELATION_NAMES.get(r["relation"], r["relation"]),
                            r["target"], label(r["target"])))
        counts["concept_relation"] += 1
    if unknown:
        counts.update({f"unknown_node:{k}": v for k, v in unknown.items()})
    return out, counts


def referenced_mesh_ids(layer: dict[str, Any]) -> set[str]:
    """`mesh:<UI>` node ids the local layer points to."""
    refs: set[str] = set()
    for c in layer.get("claims", []):
        refs.update(x for x in (c["subject"], c["object"]) if x.startswith("mesh:"))
    refs.update(d["target"] for d in layer.get("descriptions", []) if d["target"].startswith("mesh:"))
    refs.update(t for term in layer.get("lexical_terms", []) for t in term.get("denotes", []) if t.startswith("mesh:"))
    refs.update(r["target"] for r in layer.get("concept_relations", []) if r["target"].startswith("mesh:"))
    return refs


def scr_names(supplemental_xml: str | Path, wanted: set[str]) -> dict[str, str]:
    """{`mesh:<UI>`: name} for the wanted SCRs, streamed from the NLM supplemental XML (used when SCRs are not part
    of the triples but the local layer points to a few of them)."""
    from lxml import etree

    out: dict[str, str] = {}
    if not wanted:
        return out
    for _, el in etree.iterparse(str(supplemental_xml), tag="SupplementalRecord"):
        ui = "mesh:" + (el.findtext("SupplementalRecordUI") or "").strip()
        if ui in wanted:
            out[ui] = (el.findtext("SupplementalRecordName/String") or "").strip()
        el.clear()
        while el.getprevious() is not None:
            del el.getparent()[0]
    return out


def mesh_triples(snapshot: Any, *, entry_terms: bool = True, scr: bool = True) -> tuple[list[KGTriple], Counter]:
    """Official MeSH (`medevolve.mesh.MeshSnapshot`) as triples: tree parents, SCR HeadingMappedTo, scope notes
    and (optionally) terms."""
    out: list[KGTriple] = []
    counts: Counter = Counter()
    for rec in snapshot.records():
        is_scr = rec.record_type.value == "SCR"
        if is_scr and not scr:
            continue
        name = rec.preferred_label
        if is_scr:
            for uri in rec.mapped_to:
                heading = snapshot.get(uri)
                if heading is not None:
                    out.append(KGTriple(rec.uri, name, "MAPPED_TO_HEADING", heading.uri, heading.preferred_label))
                    counts["mesh_mapped_to"] += 1
        else:
            for parent in snapshot.parents(rec):
                out.append(KGTriple(rec.uri, name, "NARROWER_THAN", parent.uri, parent.preferred_label))
                counts["mesh_tree_parent"] += 1
        if rec.scope_note:
            note = one_line(rec.scope_note)
            out.append(KGTriple(rec.uri, name, "HAS_SCOPE_NOTE", text_node_id(note), note))
            counts["mesh_scope_note"] += 1
        if entry_terms:
            seen = {name.casefold()}
            for concept in rec.concepts:
                relation = ("ALSO_CALLED" if concept.preferred or concept.relation_to_preferred is None
                            else MESH_CONCEPT_RELATION_NAMES[concept.relation_to_preferred.value])
                for term in concept.terms:
                    if term.label.casefold() in seen:
                        continue
                    seen.add(term.label.casefold())
                    if relation == "ALSO_CALLED":
                        out.append(KGTriple(rec.uri, name, relation, term_node_id(term.label), term.label))
                    else:  # the non-preferred concept's term is narrower/broader/related to the record
                        out.append(KGTriple(term_node_id(term.label), term.label, relation, rec.uri, name))
                    counts["mesh_term"] += 1
    return out, counts


# --------------------------------------------------------------------------- each article's Module 2 output


def module2_triples(extractions: Iterable[Any], languages: Iterable[str] = ("vi",), *,
                    descriptions: bool = False) -> dict[str, list[KGTriple]]:
    """{document: its Module 2 claims as triples} (the triples claim precision scores), then, with `descriptions`,
    its descriptions as "<subject surface> HAS_<TYPE> <text>" (text = a node of its own, as in
    `local_layer_triples`)."""
    extractions = list(extractions)
    out: dict[str, list[KGTriple]] = defaultdict(list)
    for t in extract_triples(extractions, languages):
        out[t.document_version_id].append(KGTriple(article_node_id(t.subject), one_line(t.subject), t.relation,
                                                   article_node_id(t.object), one_line(t.object)))
    if descriptions:
        wanted = set(languages)
        for result in sorted(extractions, key=lambda r: r.document_version_id):
            if result.language not in wanted:
                continue
            surfaces = {m.mention_id: m.surface for m in result.mentions}
            for d in sorted(result.descriptions, key=lambda d: d.description_candidate_id):
                subject, text = surfaces[d.subject_mention_id], one_line(d.text)
                out[result.document_version_id].append(KGTriple(
                    article_node_id(subject), one_line(subject), f"HAS_{d.description_type or 'DESCRIPTION'}",
                    text_node_id(text), text))
    return dict(out)
