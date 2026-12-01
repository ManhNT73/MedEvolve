"""What the judge sees of a link: the excerpt around its evidence span, the head, and the target concept
(MeSH record from the NLM XML, or a local concept with its names and description). Rendered once at sampling
time, so judging needs only selection.json."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field

from kg_eval.mapping.population import MESH_PREFIX, Candidate
from medevolve.evaluation.kg_rule_metrics import EvidenceIndex, Layer, norm


class LinkItem(BaseModel):
    """One link as the judges see it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    link_id: str
    stratum: str
    link: str  # NAME_OF | NARROWER | BROADER | RELATED
    head_id: str  # term id (NAME_OF) or source concept id
    head: str  # rendered head line
    excerpt: str
    target_id: str
    target: str  # rendered target line
    document_version_id: str | None = None
    term_type: str | None = None


def excerpt(text: str, start: int, end: int, width: int = 220, min_chars: int = 120) -> str:
    """The sentence around text[start:end], the span marked «…». A short sentence (e.g. a list item or a heading)
    is extended a sentence at a time, before and after in turn, until it has `min_chars`; never more than
    `width` code points on each side of the span."""
    lo, hi = max(0, start - width), min(len(text), end + width)

    def prev_stop(i: int) -> int:
        cut = max(text.rfind(ch, lo, i) for ch in ".!?\n")
        return cut + 1 if cut >= lo else lo

    def next_stop(i: int) -> int:
        stops = [j for j in (text.find(ch, i, hi) for ch in ".!?\n") if j != -1]
        return min(stops) + 1 if stops else hi

    def short() -> bool:
        return len(" ".join(text[left:right].split())) < min_chars

    left, right = prev_stop(start), next_stop(end)
    while short() and (left > lo or right < hi):
        if left > lo:
            left = prev_stop(max(lo, left - 2))
        if short() and right < hi:
            right = next_stop(right) if text[right:hi].strip() else hi
    body = text[left:start] + "«" + text[start:end] + "»" + text[end:right]
    body = " ".join(body.split())
    return ("… " if left > 0 else "") + body + (" …" if right < len(text) else "")


def first_anchor(evidence: EvidenceIndex, evidence_ids: Iterable[str]) -> dict[str, Any] | None:
    """The first evidence span (sorted id) whose quote matches the document text."""
    for eid in sorted(evidence_ids):
        if evidence.anchored(eid):
            return evidence.spans[eid]
    return None


class MeshInfo(BaseModel):
    ui: str
    kind: str  # Descriptor | Supplementary record
    name: str
    names: list[str] = Field(default_factory=list)
    scope_note: str | None = None
    trees: list[str] = Field(default_factory=list)
    mapped_to: list[str] = Field(default_factory=list)  # SCR: names of the headings it maps to


def load_mesh_info(wanted: set[str], desc_xml: Path, supp_xml: Path | None) -> dict[str, MeshInfo]:
    """MeSH records `wanted` (mesh:UI), with the names of their tree parents."""
    from medevolve.mesh.snapshot import _iter_xml

    wanted_ui = {w[len(MESH_PREFIX):] for w in wanted}
    out: dict[str, MeshInfo] = {}
    tree_name: dict[str, str] = {}
    desc_name: dict[str, str] = {}

    def concept_terms(el) -> tuple[list[str], str | None]:
        """Terms and scope note of the preferred concept only: the other concepts of a record are often narrower
        or related, so their terms are not names of the record."""
        names, note = [], None
        for concept in el.findall("ConceptList/Concept"):
            if concept.get("PreferredConceptYN") != "Y":
                continue
            note = (concept.findtext("ScopeNote") or "").strip() or None
            for term in concept.findall("TermList/Term"):
                if term.get("IsPermutedTermYN") != "Y" and (s := (term.findtext("String") or "").strip()):
                    names.append(s)
        return names, note

    for el in _iter_xml(desc_xml, "DescriptorRecord"):
        ui = (el.findtext("DescriptorUI") or "").strip()
        name = (el.findtext("DescriptorName/String") or "").strip()
        trees = [t.text.strip() for t in el.findall("TreeNumberList/TreeNumber") if t.text]
        desc_name[ui] = name
        for t in trees:
            tree_name[t] = name
        if ui in wanted_ui:
            names, note = concept_terms(el)
            out[MESH_PREFIX + ui] = MeshInfo(ui=ui, kind="Descriptor", name=name, names=names, scope_note=note,
                                             trees=trees)
    if supp_xml is not None and any(u not in desc_name for u in wanted_ui):
        for el in _iter_xml(supp_xml, "SupplementalRecord"):
            ui = (el.findtext("SupplementalRecordUI") or "").strip()
            if ui not in wanted_ui:
                continue
            names, note = concept_terms(el)
            note = note or (el.findtext("Note") or "").strip() or None
            mapped = [desc_name.get((d.text or "").strip().lstrip("*"), (d.text or "").strip())
                      for d in el.findall("HeadingMappedToList/HeadingMappedTo/DescriptorReferredTo/DescriptorUI")]
            out[MESH_PREFIX + ui] = MeshInfo(ui=ui, kind="Supplementary record",
                                             name=(el.findtext("SupplementalRecordName/String") or "").strip(),
                                             names=names, scope_note=note, mapped_to=mapped)
    for info in out.values():  # parent names, kept on the model so rendering needs no tree map
        info.trees = [f"{t} (under: {tree_name.get(t.rsplit('.', 1)[0], 'top level')})" if "." in t else f"{t} (top level)"
                      for t in info.trees]
    return out


def _clip(text: str | None, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def render_mesh(info: MeshInfo, *, max_names: int = 6, max_note: int = 300) -> str:
    others = [n for n in info.names if norm(n) != norm(info.name)][:max_names]
    parts = [f'MeSH {info.kind} {info.ui} "{info.name}".']
    if others:
        parts.append("Other names: " + "; ".join(others) + ".")
    if info.scope_note:
        parts.append("Definition: " + _clip(info.scope_note, max_note))
    if info.trees:
        parts.append("Tree: " + "; ".join(info.trees[:3]) + ".")
    if info.mapped_to:
        parts.append("Mapped to headings: " + "; ".join(info.mapped_to[:3]) + ".")
    return " ".join(parts)


class LocalIndex:
    """Names and descriptions of the local concepts of G_T."""

    def __init__(self, layer: Layer):
        self.layer = layer
        self.names: dict[str, list[str]] = defaultdict(list)
        for t in sorted(layer.terms.values(), key=lambda t: t["term_id"]):
            for x in t.get("denotes") or []:
                self.names[x].append(t["surface"])
        self.description: dict[str, str] = {}
        for d in sorted(layer.descriptions.values(), key=lambda d: d["description_id"]):
            self.description.setdefault(d["target"], d.get("text") or "")

    def render(self, concept_id: str, *, exclude: str = "", max_names: int = 5, max_desc: int = 200,
               seed_ids: frozenset[str] = frozenset()) -> str:
        c = self.layer.concepts[concept_id]
        label = c["preferred_label"]
        others, seen = [], {norm(label), norm(exclude)}
        for n in self.names.get(concept_id, []):
            if norm(n) not in seen:
                seen.add(norm(n))
                others.append(n)
        origin = "existing concept of the Vietnamese medical KG" if concept_id in seed_ids else "concept added by the pipeline"
        parts = [f'{origin} "{label}" ({c.get("language", "vi")}, {c.get("entity_type", "?")}).']
        if others:
            parts.append("Other names: " + "; ".join(others[:max_names]) + ".")
        if self.description.get(concept_id):
            parts.append("Description: " + _clip(self.description[concept_id], max_desc))
        return " ".join(parts)


def _capitalized(text: str) -> str:
    return text[0].upper() + text[1:]


def render_items(sample: list[Candidate], *, after: Layer, seed_ids: frozenset[str], evidence: EvidenceIndex,
                 mesh: dict[str, MeshInfo]) -> list[LinkItem]:
    local = LocalIndex(after)
    items = []
    for c in sample:
        span = first_anchor(evidence, c.evidence_ids)
        text = excerpt(evidence.texts[span["document_version_id"]], span["start_char"], span["end_char"])
        if c.link == "NAME_OF":
            surface = after.terms[c.head_id]["surface"]
            kind = {"ABBREVIATION": "abbreviation", "SYNONYM": "term"}.get(c.term_type or "", "term")
            head = f'Vietnamese {kind} "{surface}".'
        else:
            surface = after.concepts[c.head_id]["preferred_label"]
            head = _capitalized(local.render(c.head_id, seed_ids=seed_ids))
        if c.target_id.startswith(MESH_PREFIX):
            if c.target_id not in mesh:
                raise ValueError(f"MeSH record {c.target_id} not found in the XML")
            target = render_mesh(mesh[c.target_id])
        else:
            target = _capitalized(local.render(c.target_id, exclude=surface, seed_ids=seed_ids))
        items.append(LinkItem(link_id=c.link_id, stratum=c.stratum, link=c.link, head_id=c.head_id, head=head,
                              excerpt=text, target_id=c.target_id, target=target,
                              document_version_id=span["document_version_id"], term_type=c.term_type))
    return items
