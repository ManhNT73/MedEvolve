"""Semantic deduplication (§7.4).

Two layers:
  * dedup keys — identify "the same change" across documents/batches, checked
    against pending proposals in the ledger;
  * KG lookups — detect content already represented in the graph snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass

from medevolve.domain.enums import Language, Polarity, RefKind
from medevolve.domain.hashing import stable_hash
from medevolve.domain.ports import ClaimView, DescriptionView, KGSnapshotReader, LexicalTermView, LocalConceptView
from medevolve.domain.refs import Ref

# ------------------------------------------------------------- dedup keys


def lexical_dedup_key(target: Ref, surface_norm: str, language: Language, term_type: str) -> str:
    return stable_hash(["LEXICAL", target.key(), surface_norm, language.value, term_type])


def link_dedup_key(term_id: str, target: Ref) -> str:
    return stable_hash(["LINK", term_id, target.key()])


def description_dedup_key(target: Ref, description_type: str, content_hash: str, language: Language) -> str:
    return stable_hash(["DESCRIPTION", target.key(), description_type, content_hash, language.value])


def claim_dedup_key(
    subject: Ref, predicate: str, obj: Ref, polarity: Polarity, modality: str, qualifiers_hash: str
) -> str:
    """§7.4 claim key + the source's modality: "may cause" and "causes" are different statements."""
    return stable_hash(["CLAIM", subject.key(), predicate, obj.key(), polarity.value, modality, qualifiers_hash])


def provisional_dedup_key(label_norm: str, language: Language, entity_type: str) -> str:
    return stable_hash(["LOCAL_CONCEPT", label_norm, language.value, entity_type])


def relation_dedup_key(source: Ref, relation: str, target: Ref) -> str:
    return stable_hash(["CONCEPT_RELATION", source.key(), relation, target.key()])


def merge_dedup_key(a: Ref, b: Ref) -> str:
    return stable_hash(["MERGE_LOCAL", *sorted([a.key(), b.key()])])


def attach_dedup_key(entity: Ref, evidence_ids: list[str]) -> str:
    return stable_hash(["ATTACH_EVIDENCE", entity.key(), sorted(evidence_ids)])


# ------------------------------------------------------------- KG lookups


@dataclass(frozen=True)
class LexicalLookup:
    official_term: bool
    denoting_term: LexicalTermView | None
    other_terms: tuple[LexicalTermView, ...]


@dataclass(frozen=True)
class ClaimLookup:
    exact: ClaimView | None
    conflicting: tuple[ClaimView, ...]
    related: tuple[ClaimView, ...]


def lookup_lexical(kg: KGSnapshotReader, target: Ref, surface_norm: str, language: Language) -> LexicalLookup:
    official = target.kind is RefKind.MESH_RECORD and kg.official_term_exists(target, surface_norm, language)
    terms = sorted(kg.find_lexical_terms(surface_norm, language), key=lambda t: t.term_id)
    denoting = next((t for t in terms if target in t.denotes), None)
    others = tuple(t for t in terms if target not in t.denotes)
    return LexicalLookup(official_term=official, denoting_term=denoting, other_terms=others)


def lookup_description(
    kg: KGSnapshotReader, target: Ref, language: Language, description_type: str, content_hash: str
) -> DescriptionView | None:
    matches = [
        d
        for d in kg.find_descriptions(target, language)
        if d.content_hash == content_hash and d.description_type == description_type
    ]
    return min(matches, key=lambda d: d.description_id) if matches else None


def lookup_claims(
    kg: KGSnapshotReader,
    subject: Ref,
    predicate: str,
    obj: Ref,
    polarity: Polarity,
    qualifiers_hash: str,
    modality: str = "ASSERTED",
) -> ClaimLookup:
    """Dedup must consider polarity, qualifiers and modality, not only S/P/O (§14.3).

    Different conditions or a different modality -> a related, separate claim; same conditions and
    opposite polarity -> a potential conflict; everything equal -> the same claim.
    """
    exact: ClaimView | None = None
    conflicting: list[ClaimView] = []
    related: list[ClaimView] = []
    for claim in sorted(kg.find_claims(subject, predicate, obj), key=lambda c: c.claim_id):
        if claim.qualifiers_hash != qualifiers_hash:
            related.append(claim)
        elif claim.polarity != polarity:
            conflicting.append(claim)
        elif claim.modality != modality:
            related.append(claim)
        else:
            exact = exact or claim
    return ClaimLookup(exact=exact, conflicting=tuple(conflicting), related=tuple(related))


def lookup_local_concepts(kg: KGSnapshotReader, label_norm: str, language: Language) -> list[LocalConceptView]:
    return sorted(kg.find_local_concepts_by_label(label_norm, language), key=lambda c: c.local_concept_id)
