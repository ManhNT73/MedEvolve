"""Stage 2 — semantic adjudication (§6.2) and the invariants every verdict must satisfy.

* `RuleAdjudicator` — deterministic, ontology-aware baseline (B3 in §17.3). It reads WHERE a
  surface matched in the vocabulary: the record's preferred term or a term of its preferred
  concept is the same concept (EXACT/SYNONYM); a term of a narrower/broader/related MeSH concept
  is NOT a synonym of the descriptor; an accepted local alias is a synonym. Candidates found only
  by lexical/embedding similarity carry no identity evidence, so the rules abstain on them.
* `enforce_invariants` — applied to every adjudicator's verdict (rules or LLM agent) before a
  result is stored: no target for NIL/AMBIGUOUS/COMPOSITE, one equivalent target at most, entity
  type guard, review flags. A RELATED/high-similarity candidate never becomes EXACT here.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from medevolve.alignment.config import AlignmentPolicyConfig
from medevolve.alignment.inputs import AlignmentRequest
from medevolve.alignment.records import AgentStep
from medevolve.alignment.retrieval import Candidate, CandidateIndex, EntryRole, MatchEvidence
from medevolve.alignment.text import match_key
from medevolve.domain.enums import (
    RESOLVABLE_MAPPING_TYPES,
    AdjudicationCertainty,
    AlignmentStatus,
    CandidateRelation,
    MappingType,
)
from medevolve.domain.local_layer import local_language_allowed
from medevolve.mesh.models import MeshConceptRelation

# Evidence of identity must come from the mention's own surface (or a Module 2 abbreviation /
# coreference link), never from a query the model invented.
SURFACE_ORIGINS = frozenset({"MENTION", "EXPANSION"})

_CONCEPT_RELATION = {
    MeshConceptRelation.NARROWER: CandidateRelation.NARROWER,
    MeshConceptRelation.BROADER: CandidateRelation.BROADER,
    MeshConceptRelation.RELATED: CandidateRelation.RELATED,
    None: CandidateRelation.RELATED,
}
_RELATION_MAPPING = {
    CandidateRelation.EXACT: MappingType.EXACT,
    CandidateRelation.SYNONYM: MappingType.SYNONYM,
    CandidateRelation.BROADER: MappingType.BROADER,
    CandidateRelation.NARROWER: MappingType.NARROWER,
    CandidateRelation.RELATED: MappingType.RELATED,
}
_EQUIVALENT = frozenset({CandidateRelation.EXACT, CandidateRelation.SYNONYM})
_NO_TARGET = frozenset({MappingType.NIL, MappingType.AMBIGUOUS, MappingType.COMPOSITE})


@dataclass(frozen=True)
class Judgement:
    relation: CandidateRelation
    certainty: AdjudicationCertainty | None = None


@dataclass
class Adjudication:
    mapping_type: MappingType
    selected_uri: str | None
    judgements: dict[str, Judgement]
    explanation: str
    adjudicator: str
    status: AlignmentStatus = AlignmentStatus.ADJUDICATED
    requires_review: bool = False
    reason_codes: list[str] = field(default_factory=list)
    uncertainty_notes: list[str] = field(default_factory=list)
    model_version: str | None = None
    prompt_version: str | None = None
    # Candidates the adjudicator added through its own SEARCH tool (LLM agent only).
    extra_candidates: list[Candidate] = field(default_factory=list)
    steps: list[AgentStep] = field(default_factory=list)


class AdjudicationFailed(RuntimeError):
    """The adjudicator produced no usable verdict. `retryable` is True for provider/budget failures."""

    def __init__(self, code: str, *, retryable: bool, steps: list[AgentStep] | None = None):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.steps = steps or []


class Adjudicator(Protocol):
    name: str

    def identity(self) -> dict[str, Any]:
        """Stable description; part of the alignment key."""
        ...

    def adjudicate(
        self, request: AlignmentRequest, candidates: list[Candidate], index: CandidateIndex, *, cross_lingual: bool
    ) -> Adjudication: ...


# ---------------------------------------------------------------- helpers


def surface_matches(candidate: Candidate) -> list[MatchEvidence]:
    return [m for m in candidate.exact_matches if m.query.origin in SURFACE_ORIGINS]


def type_compatibility(config: AlignmentPolicyConfig, entity_type: str, tree_numbers: tuple[str, ...]) -> bool | None:
    """True/False when the entity type and the record's tree numbers are known, else None (unknown)."""
    prefixes = config.entity_type_tree_prefixes.get(entity_type)
    if prefixes is None or not tree_numbers:
        return None
    return any(tree == p or tree.startswith(p) for tree in tree_numbers for p in prefixes)


def _rule_relation(matches: list[MatchEvidence]) -> CandidateRelation:
    """Strongest identity statement the vocabulary itself makes for these surface matches."""
    relations: set[CandidateRelation] = set()
    for m in matches:
        e = m.entry
        if e.role is EntryRole.RECORD_PREFERRED or e.role is EntryRole.LOCAL_LABEL:
            relations.add(CandidateRelation.EXACT)
        elif e.role is EntryRole.PREFERRED_CONCEPT_TERM:
            relations.add(CandidateRelation.SYNONYM)
        elif e.role is EntryRole.LOCAL_ALIAS:
            # An accepted alias that denotes several concepts is polysemous: not identity evidence.
            relations.add(CandidateRelation.SYNONYM if e.alias_targets == 1 else CandidateRelation.RELATED)
        else:
            relations.add(_CONCEPT_RELATION[e.concept_relation])
    for rel in (CandidateRelation.EXACT, CandidateRelation.SYNONYM, CandidateRelation.NARROWER,
                CandidateRelation.BROADER, CandidateRelation.RELATED):
        if rel in relations:
            return rel
    return CandidateRelation.UNKNOWN


# ------------------------------------------------------------ rule baseline


class RuleAdjudicator:
    name = "rule-ontology-baseline"
    version = "rule-ontology-baseline-v1"

    def __init__(self, config: AlignmentPolicyConfig):
        self.config = config

    def identity(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version}

    def adjudicate(
        self, request: AlignmentRequest, candidates: list[Candidate], index: CandidateIndex, *, cross_lingual: bool
    ) -> Adjudication:
        judgements: dict[str, Judgement] = {}
        type_blocked: list[str] = []
        for c in candidates:
            rel = _rule_relation(surface_matches(c))
            if rel in _EQUIVALENT and type_compatibility(self.config, request.entity_type, c.info.tree_numbers) is False:
                # Same string, different kind of thing (e.g. a disease name used for its pathogen).
                type_blocked.append(c.target_uri)
                judgements[c.target_uri] = Judgement(CandidateRelation.RELATED, AdjudicationCertainty.LOW)
                continue
            judgements[c.target_uri] = Judgement(rel, AdjudicationCertainty.HIGH if rel is not CandidateRelation.UNKNOWN else None)

        base = dict(judgements=judgements, adjudicator=self.version, model_version=self.version)
        equivalent = [u for u, j in judgements.items() if j.relation in _EQUIVALENT]
        partial = [
            u for u, j in judgements.items()
            if u not in type_blocked and j.relation in (CandidateRelation.NARROWER, CandidateRelation.BROADER, CandidateRelation.RELATED)
        ]

        if not equivalent and type_blocked:
            return Adjudication(
                mapping_type=MappingType.AMBIGUOUS, selected_uri=None, status=AlignmentStatus.ABSTAINED,
                explanation="The surface is a term of a concept whose MeSH category does not fit the entity type.",
                reason_codes=["ENTITY_TYPE_INCOMPATIBLE"], requires_review=True, **base,
            )
        if len(equivalent) == 1:
            uri = equivalent[0]
            rel = judgements[uri].relation
            return Adjudication(
                mapping_type=_RELATION_MAPPING[rel], selected_uri=uri,
                explanation=f"Surface matches {'the preferred term' if rel is CandidateRelation.EXACT else 'a synonym term'} of {_label(candidates, uri)}.",
                reason_codes=["EXACT_TERM_MATCH" if rel is CandidateRelation.EXACT else "SYNONYM_TERM_MATCH"], **base,
            )
        if len(equivalent) > 1:
            return Adjudication(
                mapping_type=MappingType.AMBIGUOUS, selected_uri=None, status=AlignmentStatus.ABSTAINED,
                explanation="The surface is a term of several concepts; context must decide.",
                reason_codes=["POLYSEMOUS_SURFACE"], requires_review=True, **base,
            )
        if len(partial) == 1:
            uri = partial[0]
            rel = judgements[uri].relation
            return Adjudication(
                mapping_type=_RELATION_MAPPING[rel], selected_uri=uri,
                explanation=f"Surface is a term of a {rel.value.lower()} concept under {_label(candidates, uri)}, not a synonym of it.",
                reason_codes=["SUBORDINATE_CONCEPT_TERM"], **base,
            )
        if len(partial) > 1:
            return Adjudication(
                mapping_type=MappingType.AMBIGUOUS, selected_uri=None, status=AlignmentStatus.ABSTAINED,
                explanation="The surface matches non-equivalent terms of several concepts.",
                reason_codes=["MULTIPLE_PARTIAL_MATCHES"], requires_review=True, **base,
            )
        if candidates:
            mapping = self.config.adjudication.unverified_candidates_mapping
            return Adjudication(
                mapping_type=mapping, selected_uri=None,
                status=AlignmentStatus.ABSTAINED if mapping is MappingType.AMBIGUOUS else AlignmentStatus.ADJUDICATED,
                explanation="Only similarity-based candidates; no Term/alias states identity, so no mapping is asserted.",
                reason_codes=["UNVERIFIED_CANDIDATES_ONLY"], requires_review=mapping is not MappingType.NIL, **base,
            )
        return Adjudication(
            mapping_type=MappingType.NIL, selected_uri=None,
            explanation="No candidate from the configured retrieval methods; NIL does not assert a new concept.",
            reason_codes=["NO_CANDIDATES"], **base,
        )


def _label(candidates: list[Candidate], uri: str) -> str:
    return next((c.info.label for c in candidates if c.target_uri == uri), uri)


def _direction_conflict(mapping: MappingType, request: AlignmentRequest, cand: Candidate) -> bool:
    """Same-language word containment contradicts the direction: a mention that is the target's name plus
    qualifiers ("loạn sản mức độ nhẹ" vs "loạn sản") cannot be BROADER; one contained in the target's name
    cannot be NARROWER. Only surfaces in the mention's own language are compared (no translation)."""
    mention = f" {match_key(request.surface)} "
    names = {match_key(m.entry.surface) for m in cand.matches if m.entry.lang == request.language}
    if cand.info.record_type == "LOCAL_CONCEPT" and cand.info.language == request.language:
        names.add(match_key(cand.info.label))
    for name in names:
        if not name or f" {name} " == mention:
            continue
        if mapping is MappingType.BROADER and f" {name} " in mention:
            return True
        if mapping is MappingType.NARROWER and mention in f" {name} ":
            return True
    return False


# ------------------------------------------------------------- invariants


def enforce_invariants(
    adj: Adjudication,
    request: AlignmentRequest,
    candidates: list[Candidate],
    config: AlignmentPolicyConfig,
    *,
    cross_lingual: bool,
    official_language_covered: bool,
) -> Adjudication:
    """Make the verdict safe to publish whatever produced it. Only ever weakens a verdict."""
    by_uri = {c.target_uri: c for c in candidates}
    codes = list(adj.reason_codes)
    notes = list(adj.uncertainty_notes)
    mapping, selected, review, status = adj.mapping_type, adj.selected_uri, adj.requires_review, adj.status
    judgements = {u: j for u, j in adj.judgements.items() if u in by_uri}

    def abstain(code: str, note: str) -> None:
        nonlocal mapping, selected, review, status
        mapping, selected, review = MappingType.AMBIGUOUS, None, True
        status = AlignmentStatus.ABSTAINED if status is AlignmentStatus.ADJUDICATED else status
        codes.append(code)
        notes.append(note)

    if selected is not None and selected not in by_uri:
        abstain("SELECTED_NOT_A_CANDIDATE", "The verdict selected a target that was not among the candidates.")
    elif (
        selected is not None
        and by_uri[selected].info.record_type == "LOCAL_CONCEPT"
        and not local_language_allowed(request.language, by_uri[selected].info.language)
    ):
        # local-layer-design.md §4: only VI–VI / ZH–ZH between a mention and a local concept.
        abstain("LANGUAGE_PAIR_NOT_ALLOWED",
                f"A {request.language} mention cannot be aligned to a {by_uri[selected].info.language} local concept.")
    if mapping in _NO_TARGET:
        selected = None
    if mapping in RESOLVABLE_MAPPING_TYPES:
        if selected is None:
            abstain("EQUIVALENCE_WITHOUT_TARGET", "An equivalence verdict needs exactly one target.")
        else:
            others = [u for u, j in judgements.items() if u != selected and j.relation in _EQUIVALENT]
            if others:
                abstain("MULTIPLE_EQUIVALENT_CANDIDATES", "More than one candidate was judged equivalent.")
            elif (j := judgements.get(selected)) is None or j.relation not in _EQUIVALENT:
                abstain("RELATION_DOES_NOT_SUPPORT_EQUIVALENCE", "The selected candidate was not judged EXACT/SYNONYM.")
    if selected is not None and mapping in RESOLVABLE_MAPPING_TYPES:
        cand = by_uri[selected]
        compatible = type_compatibility(config, request.entity_type, cand.info.tree_numbers)
        if compatible is False:
            abstain(
                "ENTITY_TYPE_INCOMPATIBLE",
                f"{request.entity_type} mention vs. {cand.info.label} in tree {', '.join(cand.info.tree_numbers)}.",
            )
        elif not surface_matches(cand) and config.adjudication.review_model_only_equivalence:
            review = True
            codes.append("EQUIVALENCE_WITHOUT_TERM_MATCH")
    if mapping in (MappingType.BROADER, MappingType.NARROWER, MappingType.RELATED) and selected is not None:
        j = judgements.get(selected)
        if j is None or _RELATION_MAPPING.get(j.relation) is not mapping:
            selected = None
            codes.append("PARTIAL_RELATION_TARGET_DROPPED")
        elif _direction_conflict(mapping, request, by_uri[selected]):
            # decision-log 2026-11-29: ~2/5 of the BROADER relations of the VietMedKG run were inverted.
            selected = None
            codes.append("RELATION_DIRECTION_INCONSISTENT")
            notes.append("The mention's own words contain the target's name (or the reverse), so the direction "
                         "given cannot hold; no relation is asserted.")
    if mapping in (MappingType.AMBIGUOUS, MappingType.COMPOSITE):
        review = True
    if mapping is MappingType.NIL:
        if any(j.relation in _EQUIVALENT for j in judgements.values()):
            abstain("NIL_WITH_EQUIVALENT_CANDIDATE", "NIL contradicts a candidate judged equivalent.")
        elif (
            config.adjudication.review_nil_without_cross_lingual_retrieval
            and not cross_lingual
            and not official_language_covered
        ):
            review = True
            codes.append("CROSS_LINGUAL_RETRIEVAL_UNAVAILABLE")
            notes.append(
                f"No {request.language} terms in the MeSH snapshot and no cross-lingual retrieval ran; "
                "NIL may only reflect the language gap."
            )
    return replace(
        adj,
        mapping_type=mapping,
        selected_uri=selected,
        judgements=judgements,
        requires_review=review,
        status=status,
        reason_codes=list(dict.fromkeys(codes)),
        uncertainty_notes=list(dict.fromkeys(notes)),
    )
