"""Local layer model and language scope (local-layer-design.md, decision 2026-11-26).

Official MeSH stays the base. The local layer holds two groups of records:

* **Information objects** — alias, description and claim, each with its own content, language,
  provenance (evidence -> document version -> source) and review status. They attach to a concept
  (MeSH or local) through a concept reference: `target_ref` for aliases and descriptions,
  `subject_ref` / `object_ref` for claims. Read together with the concept as its "local information".
* **Local concept graph** — new concepts in a MeSH-compatible structure (Record -> Concepts[] ->
  Terms[], preferred label, scope note, relations), with their own `MEDE:LC:` IDs, `origin=MEDEVOLVE`,
  source language, evidence, status and history; plus the relations/mappings allowed between them.
  A local concept never becomes an NLM record: no MeSH UI, no tree number.

Language scope (§4 of the design): only VI–EN, VI–VI, ZH–EN and ZH–ZH. EN is the official MeSH side;
local concepts come from VI or ZH sources. A VI mention/information object may reach MeSH or a local VI
concept, never a local ZH one (and vice versa). Candidates are filtered by the language of the original
mention, not by the language of a query an agent wrote. No VI<->ZH translation, and English is never a
detour to link or merge a local VI concept with a local ZH one.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, model_validator

from medevolve.domain.enums import Language, RefKind, UpdateAction
from medevolve.domain.refs import Ref
from medevolve.domain.schemas import ContractModel

# ------------------------------------------------------------------ language scope

# Languages a local concept (and the information about it) may come from.
LOCAL_LANGUAGES: frozenset[Language] = frozenset({Language.VI, Language.ZH})
# The official MeSH side of every allowed pair.
MESH_LANGUAGE = Language.EN
# The four pairs (information/mention language, target side) the design allows.
ALLOWED_PAIRS: frozenset[tuple[str, str]] = frozenset({("vi", "en"), ("vi", "vi"), ("zh", "en"), ("zh", "zh")})


def scope_language(language: Language | str | None) -> Language | None:
    """The local language an information object or mention is bound to: vi or zh; None otherwise
    (e.g. `mixed`), in which case only the official MeSH side is reachable."""
    if language is None:
        return None
    try:
        lang = Language(str(language))
    except ValueError:
        return None
    return lang if lang in LOCAL_LANGUAGES else None


def official_term_allowed(mention_language: Language | str | None, term_language: str) -> bool:
    """Official MeSH terms a mention may be compared with: English (the MeSH side) or, when the
    snapshot carries a licensed translation, terms in the mention's own language. Never the other
    local language."""
    scope = scope_language(mention_language)
    return term_language == MESH_LANGUAGE.value or (scope is not None and term_language == scope.value)


def local_language_allowed(info_language: Language | str | None, local_language: Language | str | None) -> bool:
    """A local record (concept label, local alias) is reachable only from its own language."""
    scope = scope_language(info_language)
    return scope is not None and local_language is not None and str(local_language) == scope.value


def concept_pair_allowed(
    info_language: Language | str | None, target: Ref, target_language: Language | str | None
) -> bool:
    """May information in `info_language` attach to / be resolved to `target`?

    MeSH concepts are the EN side and allowed from vi and zh (VI–EN, ZH–EN). Local concepts only from
    their own language (VI–VI, ZH–ZH). Anything else is out of scope."""
    if target.kind is RefKind.MESH_RECORD:
        return True
    if target.kind is RefKind.LOCAL_CONCEPT:
        return local_language_allowed(info_language, target_language)
    return False


def local_pair_allowed(a_language: Language | str | None, b_language: Language | str | None) -> bool:
    """Two local concepts may be linked, deduplicated or merged only within one language."""
    return scope_language(a_language) is not None and str(a_language) == str(b_language)


# ------------------------------------------------------------------ output groups


class OutputGroup(StrEnum):
    """The two kinds of local-layer output Module 4 proposes and Module 6 writes."""

    INFORMATION_OBJECT = "INFORMATION_OBJECT"
    CONCEPT_GRAPH = "CONCEPT_GRAPH"


class InformationKind(StrEnum):
    ALIAS = "ALIAS"
    DESCRIPTION = "DESCRIPTION"
    CLAIM = "CLAIM"


INFORMATION_KIND_OF_ACTION: dict[UpdateAction, InformationKind] = {
    UpdateAction.LINK: InformationKind.ALIAS,
    UpdateAction.ENRICH_LEXICAL: InformationKind.ALIAS,
    UpdateAction.ENRICH_DESCRIPTION: InformationKind.DESCRIPTION,
    UpdateAction.ENRICH_CLAIM: InformationKind.CLAIM,
}
CONCEPT_GRAPH_ACTIONS: frozenset[UpdateAction] = frozenset(
    {UpdateAction.CREATE_PROVISIONAL, UpdateAction.LINK_RELATION, UpdateAction.MERGE_LOCAL}
)
INFORMATION_KIND_OF_REF: dict[RefKind, InformationKind] = {
    RefKind.LEXICAL_TERM: InformationKind.ALIAS,
    RefKind.DESCRIPTION: InformationKind.DESCRIPTION,
    RefKind.MEDICAL_CLAIM: InformationKind.CLAIM,
}


def output_group_of(action: UpdateAction, entity_kind: RefKind | None = None) -> OutputGroup | None:
    """Which local-layer group a mutating action writes; None for the non-mutating outcomes.

    ATTACH_EVIDENCE adds an evidence reference to an existing record: an information object (alias,
    description, claim) or a local concept."""
    if action in INFORMATION_KIND_OF_ACTION:
        return OutputGroup.INFORMATION_OBJECT
    if action in CONCEPT_GRAPH_ACTIONS:
        return OutputGroup.CONCEPT_GRAPH
    if action is UpdateAction.ATTACH_EVIDENCE:
        return OutputGroup.CONCEPT_GRAPH if entity_kind is RefKind.LOCAL_CONCEPT else OutputGroup.INFORMATION_OBJECT
    return None


# ------------------------------------------------------------------ local concept record (MeSH-compatible)

LOCAL_RECORD_TYPE = "LOCAL"
PREFERRED_LABEL_TERM = "PREFERRED_LABEL"


class LocalTerm(ContractModel):
    """A term of a local concept, shaped like `mesh.models.MeshTerm` (source = MEDEVOLVE)."""

    label: str = Field(min_length=1)
    lang: str = Field(min_length=2, max_length=8)
    term_type: str = PREFERRED_LABEL_TERM
    concept_preferred: bool = False
    record_preferred: bool = False
    source: Literal["MEDEVOLVE"] = "MEDEVOLVE"
    term_id: str | None = None
    # Review state of the term: the preferred label follows the concept; aliases carry their own.
    status: str | None = None


class LocalConceptUnit(ContractModel):
    """A concept inside a local record, shaped like `mesh.models.MeshConcept`."""

    preferred: bool = False
    relation_to_preferred: Literal["NRW", "BRD", "REL"] | None = None
    terms: list[LocalTerm] = Field(min_length=1)
    scope_note: str | None = None


class LocalConceptRecord(ContractModel):
    """A new concept of the local layer: Record -> Concepts[] -> Terms[] like a MeSH record, but with
    a `MEDE:LC:` ID, `origin=MEDEVOLVE`, a source language, evidence, status and history of its own.
    It never carries an NLM UI or an official tree number."""

    concept_id: str = Field(pattern=r"^MEDE:LC:[0-9a-f-]{36}$")
    record_type: Literal["LOCAL"] = LOCAL_RECORD_TYPE
    preferred_label: str = Field(min_length=1)
    language: Language
    entity_type: str | None = None
    status: str
    record_status: str = "ACTIVE"
    origin: Literal["MEDEVOLVE"] = "MEDEVOLVE"
    tree_numbers: list[str] = Field(default_factory=list, max_length=0)
    concepts: list[LocalConceptUnit] = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    proposal_id: str | None = None

    @model_validator(mode="after")
    def _structure(self) -> LocalConceptRecord:
        preferred = [c for c in self.concepts if c.preferred]
        if len(preferred) != 1:
            raise ValueError(f"{self.concept_id}: a local record has exactly one preferred concept")
        if self.language not in LOCAL_LANGUAGES:
            raise ValueError(f"{self.concept_id}: local concepts come from vi or zh sources, not {self.language}")
        return self

    @property
    def preferred_concept(self) -> LocalConceptUnit:
        return next(c for c in self.concepts if c.preferred)

    @property
    def scope_note(self) -> str | None:
        return self.preferred_concept.scope_note


def initial_local_record_props(
    *, preferred_label: str, language: str, label_term_id: str
) -> dict[str, Any]:
    """The MeSH-compatible structure stored on a new LocalConcept node: one preferred concept whose
    only term is the record-preferred label. Aliases accepted later are read back as further terms."""
    return {
        "record_type": LOCAL_RECORD_TYPE,
        "tree_numbers": [],
        "concepts": [
            {
                "preferred": True,
                "relation_to_preferred": None,
                "scope_note": None,
                "terms": [
                    {
                        "label": preferred_label,
                        "lang": language,
                        "term_type": PREFERRED_LABEL_TERM,
                        "concept_preferred": True,
                        "record_preferred": True,
                        "source": "MEDEVOLVE",
                        "term_id": label_term_id,
                    }
                ],
            }
        ],
    }


# ------------------------------------------------------------------ read models


class EvidenceRef(ContractModel):
    evidence_id: str
    stance: str | None = None


class AliasObject(ContractModel):
    kind: Literal["ALIAS"] = "ALIAS"
    object_id: str
    target_ref: Ref
    surface: str
    language: str
    term_type: str
    mapping_type: str | None = None
    review_status: str | None = None
    record_status: str
    proposal_id: str | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list)


class DescriptionObject(ContractModel):
    kind: Literal["DESCRIPTION"] = "DESCRIPTION"
    object_id: str
    target_ref: Ref
    text: str
    language: str
    description_type: str
    review_status: str | None = None
    record_status: str
    proposal_id: str | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list)


class ClaimObject(ContractModel):
    kind: Literal["CLAIM"] = "CLAIM"
    object_id: str
    # Role of the concept being read in this claim.
    role: Literal["SUBJECT", "OBJECT"]
    subject_ref: Ref
    predicate: str
    object_ref: Ref
    polarity: str
    modality: str
    qualifiers: list[dict[str, Any]] | dict[str, Any] = Field(default_factory=list)
    language: str | None = None
    review_status: str | None = None
    record_status: str
    proposal_id: str | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list)


class LocalInformation(ContractModel):
    aliases: list[AliasObject] = Field(default_factory=list)
    descriptions: list[DescriptionObject] = Field(default_factory=list)
    claims: list[ClaimObject] = Field(default_factory=list)


class ConceptLink(ContractModel):
    """An allowed link of the concept graph, seen from the concept being read."""

    link_type: Literal["CONCEPT_RELATION", "CANDIDATE_MATCH", "SUPERSEDED_BY"]
    direction: Literal["OUT", "IN"]
    other_ref: Ref
    relation: str | None = None
    status: str | None = None
    record_status: str
    evidence_ids: list[str] = Field(default_factory=list)


class ConceptView(ContractModel):
    """A concept (official or local) with the local information attached to it and its allowed links."""

    ref: Ref
    layer: Literal["MESH", "LOCAL"]
    revision: int
    mesh_snapshot_id: str
    # MeSH: the official record as projected (ID, terms); local: a `LocalConceptRecord`.
    concept: dict[str, Any]
    local_information: LocalInformation
    links: list[ConceptLink] = Field(default_factory=list)
