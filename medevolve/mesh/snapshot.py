"""Read-only, pinned MeSH snapshot + loaders (§2.1, §9.4, D3).

Loaders:
  * `load_mesh_json`  — repository fixture format (rich, or the simple `mesh_records` list of a
                        KG snapshot fixture). Placeholder IDs are allowed for fixtures.
  * `load_nlm_xml`    — NLM `descYYYY.xml` (+ optional `suppYYYY.xml`) release files, streamed.

The snapshot exposes no mutators: only the dedicated MeSH import/sync job may build a new
snapshot, and agents never write official MeSH content (§9.2 rule 1).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from medevolve.domain.hashing import stable_hash
from medevolve.mesh.models import (
    MESH_URI_PREFIX,
    MeshConcept,
    MeshConceptRelation,
    MeshRecord,
    MeshRecordType,
    MeshSnapshotManifest,
    MeshTerm,
    infer_record_type,
)

_INVERSE = {
    MeshConceptRelation.NARROWER: MeshConceptRelation.BROADER,
    MeshConceptRelation.BROADER: MeshConceptRelation.NARROWER,
    MeshConceptRelation.RELATED: MeshConceptRelation.RELATED,
}


class MeshSnapshot:
    def __init__(self, records: Iterable[MeshRecord], manifest: MeshSnapshotManifest):
        by_uri: dict[str, MeshRecord] = {}
        by_tree: dict[str, MeshRecord] = {}
        for record in records:
            if record.uri in by_uri:
                raise ValueError(f"duplicate MeSH record {record.mesh_id}")
            by_uri[record.uri] = record
            for tree in record.tree_numbers:
                by_tree[tree] = record
        if manifest.record_count != len(by_uri):
            raise ValueError(f"manifest says {manifest.record_count} records, got {len(by_uri)}")
        self._by_uri: Mapping[str, MeshRecord] = MappingProxyType(by_uri)
        self._by_tree: Mapping[str, MeshRecord] = MappingProxyType(by_tree)
        self._manifest = manifest

    @property
    def manifest(self) -> MeshSnapshotManifest:
        return self._manifest

    @property
    def snapshot_id(self) -> str:
        return self._manifest.mesh_snapshot_id

    def __len__(self) -> int:
        return len(self._by_uri)

    def records(self) -> Iterator[MeshRecord]:
        return iter(self._by_uri.values())

    def get(self, uri: str) -> MeshRecord | None:
        return self._by_uri.get(uri)

    def tree_numbers(self, record: MeshRecord) -> tuple[str, ...]:
        """Tree numbers that place the record in the hierarchy; an SCR inherits its mapped descriptors'."""
        if record.tree_numbers or record.record_type is not MeshRecordType.SCR:
            return record.tree_numbers
        trees: list[str] = []
        for uri in record.mapped_to:
            heading = self._by_uri.get(uri)
            if heading is not None:
                trees.extend(heading.tree_numbers)
        return tuple(sorted(set(trees)))

    def parents(self, record: MeshRecord) -> list[MeshRecord]:
        """Direct tree parents (official hierarchy only; nothing inferred, §10.3)."""
        out: dict[str, MeshRecord] = {}
        for tree in record.tree_numbers:
            if "." not in tree:
                continue
            parent = self._by_tree.get(tree.rsplit(".", 1)[0])
            if parent is not None:
                out[parent.uri] = parent
        if record.record_type is MeshRecordType.SCR:
            for uri in record.mapped_to:
                if (heading := self._by_uri.get(uri)) is not None:
                    out[heading.uri] = heading
        return [out[k] for k in sorted(out)]


# ------------------------------------------------------------------ JSON


def _strip_uri(value: str) -> str:
    value = value.strip()
    return value[len(MESH_URI_PREFIX) :] if value.lower().startswith(MESH_URI_PREFIX) else value


def _record_from_json(rec: dict[str, Any]) -> MeshRecord:
    mesh_id = _strip_uri(rec.get("mesh_id") or rec["mesh_uri"])
    record_type = MeshRecordType(rec["record_type"]) if rec.get("record_type") else infer_record_type(mesh_id)
    if record_type is None:
        # Fixture placeholder IDs carry no type; treat them as descriptors and say so in the fixture.
        record_type = MeshRecordType.DESCRIPTOR

    raw_concepts = rec.get("concepts")
    if raw_concepts is None:
        # Simple form (KG snapshot fixture): one preferred concept holding all terms.
        raw_concepts = [{"preferred": True, "terms": rec.get("terms", [])}]
    preferred_label = rec.get("preferred_label")
    if preferred_label is None:
        pref_terms = next((c for c in raw_concepts if c.get("preferred")), raw_concepts[0])["terms"]
        english = [t for t in pref_terms if t.get("lang", "en") == "en"]
        preferred_label = (english or pref_terms)[0]["label"]

    concepts = []
    for c in raw_concepts:
        preferred = bool(c.get("preferred"))
        terms = tuple(
            MeshTerm(
                label=t["label"],
                lang=t.get("lang", "en"),
                term_ui=t.get("term_ui"),
                concept_preferred=bool(t.get("concept_preferred", i == 0)),
                record_preferred=bool(t.get("record_preferred", preferred and t["label"] == preferred_label)),
                source=t.get("source", "NLM"),
            )
            for i, t in enumerate(c["terms"])
        )
        relation = c.get("relation")
        concepts.append(
            MeshConcept(
                concept_ui=c.get("concept_ui"),
                preferred=preferred,
                relation_to_preferred=MeshConceptRelation(relation) if relation and not preferred else None,
                terms=terms,
                scope_note=c.get("scope_note") or (rec.get("scope_note") if preferred else None),
            )
        )
    return MeshRecord(
        mesh_id=mesh_id,
        record_type=record_type,
        preferred_label=preferred_label,
        active=rec.get("active", True),
        tree_numbers=tuple(rec.get("tree_numbers", [])),
        concepts=tuple(concepts),
        mapped_to=tuple(MESH_URI_PREFIX + _strip_uri(u) for u in rec.get("mapped_to", [])),
    )


def mesh_snapshot_from_data(data: dict[str, Any], *, source_name: str = "<inline>") -> MeshSnapshot:
    raw = data.get("records", data.get("mesh_records"))
    if raw is None:
        raise ValueError("MeSH JSON needs `records` (rich format) or `mesh_records` (KG snapshot fixture)")
    records = [_record_from_json(r) for r in raw]
    manifest = MeshSnapshotManifest(
        mesh_snapshot_id=data["mesh_snapshot_id"],
        release_identifier=data.get("release_identifier"),
        source_digest=stable_hash({"mesh_snapshot_id": data["mesh_snapshot_id"], "records": raw}),
        source_files=(source_name,),
        record_count=len(records),
    )
    return MeshSnapshot(records, manifest)


def load_mesh_json(path: str | Path) -> MeshSnapshot:
    path = Path(path)
    return mesh_snapshot_from_data(json.loads(path.read_text(encoding="utf-8")), source_name=path.name)


# ------------------------------------------------------------- NLM XML


def _file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _concepts_from_xml(record_el: Any) -> tuple[MeshConcept, ...]:
    raw: list[dict[str, Any]] = []
    relations: list[tuple[str, str, str]] = []
    for concept_el in record_el.findall("ConceptList/Concept"):
        terms = []
        for term_el in concept_el.findall("TermList/Term"):
            if term_el.get("IsPermutedTermYN") == "Y":
                continue
            terms.append(
                MeshTerm(
                    label=(term_el.findtext("String") or "").strip(),
                    lang="en",
                    term_ui=term_el.findtext("TermUI"),
                    concept_preferred=term_el.get("ConceptPreferredTermYN") == "Y",
                    record_preferred=term_el.get("RecordPreferredTermYN") == "Y",
                )
            )
        for rel_el in concept_el.findall("ConceptRelationList/ConceptRelation"):
            relations.append(
                (rel_el.findtext("Concept1UI") or "", rel_el.findtext("Concept2UI") or "", rel_el.get("RelationName") or "")
            )
        raw.append(
            {
                "ui": concept_el.findtext("ConceptUI"),
                "preferred": concept_el.get("PreferredConceptYN") == "Y",
                "terms": tuple(t for t in terms if t.label),
                "scope_note": (concept_el.findtext("ScopeNote") or "").strip() or None,
            }
        )
    preferred_ui = next((c["ui"] for c in raw if c["preferred"]), None)
    rel_of: dict[str, MeshConceptRelation] = {}
    for c1, c2, name in relations:
        try:
            rel = MeshConceptRelation(name)
        except ValueError:
            continue
        if c1 == preferred_ui:
            rel_of[c2] = rel
        elif c2 == preferred_ui:
            rel_of[c1] = _INVERSE[rel]
    return tuple(
        MeshConcept(
            concept_ui=c["ui"],
            preferred=c["preferred"],
            relation_to_preferred=None if c["preferred"] else rel_of.get(c["ui"]),
            terms=c["terms"],
            scope_note=c["scope_note"],
        )
        for c in raw
        if c["terms"]
    )


def _iter_xml(path: Path, tag: str) -> Iterator[Any]:
    from lxml import etree

    for _, element in etree.iterparse(str(path), events=("end",), tag=tag, resolve_entities=False, no_network=True):
        yield element
        element.clear(keep_tail=False)


def nlm_release_names(descriptor_xml: str | Path, supplemental_xml: str | Path | None = None) -> tuple[str, str]:
    """Default (snapshot id, release identifier) of NLM release files, e.g. `mesh-desc2026-supp2026`.

    Descriptors alone and descriptors + SCRs are different snapshots: a KG built on one is refused
    by the other, and alignment keys (which carry the source digest) never mix them.
    """
    desc = Path(descriptor_xml)
    if supplemental_xml is None:
        return f"mesh-{desc.stem}", desc.name
    supp = Path(supplemental_xml)
    return f"mesh-{desc.stem}-{supp.stem}", f"{desc.name}+{supp.name}"


def load_nlm_xml(
    descriptor_xml: str | Path,
    supplemental_xml: str | Path | None = None,
    *,
    mesh_snapshot_id: str,
    release_identifier: str | None = None,
) -> MeshSnapshot:
    """Build a snapshot from NLM release XML. Terms are English (`lang=en`); translations come separately."""
    files = [Path(descriptor_xml)] + ([Path(supplemental_xml)] if supplemental_xml else [])
    records: list[MeshRecord] = []
    for el in _iter_xml(files[0], "DescriptorRecord"):
        ui = (el.findtext("DescriptorUI") or "").strip()
        concepts = _concepts_from_xml(el)
        if not ui or not concepts:
            continue
        records.append(
            MeshRecord(
                mesh_id=ui,
                record_type=MeshRecordType.DESCRIPTOR,
                preferred_label=(el.findtext("DescriptorName/String") or "").strip(),
                tree_numbers=tuple(t.text.strip() for t in el.findall("TreeNumberList/TreeNumber") if t.text),
                concepts=concepts,
            )
        )
    if supplemental_xml:
        for el in _iter_xml(files[1], "SupplementalRecord"):
            ui = (el.findtext("SupplementalRecordUI") or "").strip()
            concepts = _concepts_from_xml(el)
            if not ui or not concepts:
                continue
            mapped = sorted(
                {
                    MESH_URI_PREFIX + (d.text or "").strip().lstrip("*")
                    for d in el.findall("HeadingMappedToList/HeadingMappedTo/DescriptorReferredTo/DescriptorUI")
                    if d.text and (d.text or "").strip().lstrip("*").startswith("D")
                }
            )
            records.append(
                MeshRecord(
                    mesh_id=ui,
                    record_type=MeshRecordType.SCR,
                    preferred_label=(el.findtext("SupplementalRecordName/String") or "").strip(),
                    concepts=concepts,
                    mapped_to=tuple(mapped),
                )
            )
    digest = hashlib.sha256("\n".join(f"{p.name}:{_file_digest(p)}" for p in files).encode("utf-8")).hexdigest()
    manifest = MeshSnapshotManifest(
        mesh_snapshot_id=mesh_snapshot_id,
        release_identifier=release_identifier,
        source_digest=digest,
        source_files=tuple(p.name for p in files),
        record_count=len(records),
    )
    return MeshSnapshot(records, manifest)


def kg_mesh_records(snapshot: MeshSnapshot) -> list[dict[str, Any]]:
    """`mesh_records` section of a KG snapshot fixture: the projection of every active record and
    ALL its terms (MeSHRecord-[:HAS_TERM]->MeSHTerm, §10.3), so Module 4 sees the same official terms."""
    return [
        {
            "mesh_uri": r.uri,
            "terms": [{"label": t.label, "lang": t.lang} for c in r.concepts for t in c.terms],
        }
        for r in sorted(snapshot.records(), key=lambda r: r.uri)
        if r.active
    ]


def with_mesh_records(kg_data: dict[str, Any], snapshot: MeshSnapshot) -> dict[str, Any]:
    """A KG fixture that carries only a local layer (no `mesh_records`, e.g. an imported external KG)
    gets the projection of `snapshot`; a fixture with its own `mesh_records` is returned unchanged.
    The fixture must be pinned to the same snapshot."""
    if kg_data.get("mesh_snapshot_id") != snapshot.snapshot_id:
        raise ValueError(f"KG fixture pinned to {kg_data.get('mesh_snapshot_id')}, not {snapshot.snapshot_id}")
    if "mesh_records" in kg_data:
        return kg_data
    return {**kg_data, "mesh_records": kg_mesh_records(snapshot)}


def diff_snapshots(old: MeshSnapshot, new: MeshSnapshot) -> dict[str, list[str]]:
    """What changed between two releases (§9.4 step 2), by URI. Nothing is remapped automatically."""

    def terms(record: MeshRecord) -> set[tuple[str, str, bool]]:
        return {(t.label, t.lang, c.preferred) for c in record.concepts for t in c.terms}

    out: dict[str, list[str]] = {"removed": [], "deactivated": [], "terms_changed": [], "tree_changed": [], "added": []}
    for record in old.records():
        current = new.get(record.uri)
        if current is None:
            out["removed"].append(record.uri)
        elif record.active and not current.active:
            out["deactivated"].append(record.uri)
        else:
            if terms(record) != terms(current) or record.preferred_label != current.preferred_label:
                out["terms_changed"].append(record.uri)
            if old.tree_numbers(record) != new.tree_numbers(current):
                out["tree_changed"].append(record.uri)
    out["added"] = [r.uri for r in new.records() if old.get(r.uri) is None]
    return {k: sorted(v) for k, v in out.items()}
