"""Native MeSH record model (§2.1, §10.2).

MeSH is not a flat list of descriptor IDs with English labels: a Descriptor or a
Supplementary Concept Record (SCR) groups Concepts, each Concept groups Terms, and
only the preferred Concept is the record's meaning. Terms of a non-preferred Concept
are narrower/broader/related to it, NOT synonyms. These types keep that structure and
the official identifiers; nothing here is ever written by MedEvolve (read-only, §9.2).
"""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

MESH_URI_PREFIX = "mesh:"
_UI_PATTERN = re.compile(r"^(?P<kind>[DCQ])\d+$")


class MeshRecordType(StrEnum):
    DESCRIPTOR = "DESCRIPTOR"
    SCR = "SCR"
    QUALIFIER = "QUALIFIER"


class MeshConceptRelation(StrEnum):
    """Relation of a non-preferred Concept to the record's preferred Concept (MeSH `ConceptRelation`)."""

    NARROWER = "NRW"
    BROADER = "BRD"
    RELATED = "REL"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MeshTerm(_Frozen):
    label: str = Field(min_length=1)
    lang: str = Field(default="en", min_length=2, max_length=8)
    term_ui: str | None = None
    concept_preferred: bool = False
    record_preferred: bool = False
    # Who supplied the term: "NLM" for the official release, or the id of a licensed translation.
    source: str = "NLM"


class MeshConcept(_Frozen):
    concept_ui: str | None = None
    preferred: bool = False
    # Only for non-preferred concepts. None = the release does not state it.
    relation_to_preferred: MeshConceptRelation | None = None
    terms: tuple[MeshTerm, ...] = Field(min_length=1)
    scope_note: str | None = None


class MeshRecord(_Frozen):
    mesh_id: str = Field(min_length=1)
    record_type: MeshRecordType
    preferred_label: str = Field(min_length=1)
    active: bool = True
    tree_numbers: tuple[str, ...] = ()
    concepts: tuple[MeshConcept, ...] = Field(min_length=1)
    # SCR only: descriptors the SCR is mapped to (HeadingMappedTo), as `mesh:<UI>` URIs.
    mapped_to: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _structure(self) -> MeshRecord:
        preferred = [c for c in self.concepts if c.preferred]
        if len(preferred) != 1:
            raise ValueError(f"{self.mesh_id}: a record has exactly one preferred concept, got {len(preferred)}")
        if any(c.relation_to_preferred is not None for c in preferred):
            raise ValueError(f"{self.mesh_id}: the preferred concept has no relation to itself")
        if self.mapped_to and self.record_type is not MeshRecordType.SCR:
            raise ValueError(f"{self.mesh_id}: only SCRs have HeadingMappedTo descriptors")
        return self

    @property
    def uri(self) -> str:
        return MESH_URI_PREFIX + self.mesh_id

    @property
    def preferred_concept(self) -> MeshConcept:
        return next(c for c in self.concepts if c.preferred)

    @property
    def scope_note(self) -> str | None:
        return self.preferred_concept.scope_note


def infer_record_type(mesh_id: str) -> MeshRecordType | None:
    """MeSH unique identifiers encode the record type: D = descriptor, C = SCR, Q = qualifier."""
    match = _UI_PATTERN.match(mesh_id)
    if not match:
        return None
    return {"D": MeshRecordType.DESCRIPTOR, "C": MeshRecordType.SCR, "Q": MeshRecordType.QUALIFIER}[match["kind"]]


class MeshSnapshotManifest(_Frozen):
    """Pins exactly which MeSH data was used (§2.1, D3): NLM updates SCR/RDF more often than yearly."""

    mesh_snapshot_id: str = Field(min_length=1)
    release_identifier: str | None = None
    # SHA-256 over the source files (or canonical fixture JSON) the snapshot was built from.
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_files: tuple[str, ...] = ()
    record_count: int = Field(ge=0)
