"""The triples in scope: Module 2 claims of the in-scope languages, and the seeded document samples."""

from __future__ import annotations

import random
from collections import defaultdict
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field

from kg_eval.core.endpoints import EvalConfig
from medevolve.domain.hashing import stable_hash
from medevolve.domain.schemas import ExtractionResult


class ClaimEvalConfig(EvalConfig):
    prompt_version: str = "triple-quality-v1"
    languages: list[str] = Field(default_factory=lambda: ["vi"], min_length=1)
    llm_documents: int | None = Field(default=None, ge=1)  # None = every in-scope document with triples
    human_documents: int | None = Field(default=None, ge=1)  # None = every LLM-judged document
    max_triples_per_call: int = Field(default=5, ge=1)


class TripleItem(BaseModel):
    """One extracted triple as the judges see it, plus the fields the report groups by."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    triple_id: str
    document_version_id: str
    extraction_run_id: str
    claim_candidate_id: str
    language: str
    subject: str
    subject_type: str
    relation: str  # predicate, NOT_<predicate> when the claim is NEGATIVE
    predicate: str
    polarity: str
    object: str
    object_type: str


def relation_label(predicate: str, polarity: str) -> str:
    return f"NOT_{predicate}" if polarity == "NEGATIVE" else predicate


def triple_id_for(document_version_id: str, extraction_run_id: str, claim_candidate_id: str) -> str:
    return "T-" + stable_hash([document_version_id, extraction_run_id, claim_candidate_id])[:16]


def extract_triples(extractions: Iterable[ExtractionResult], languages: Iterable[str] = ("vi",)) -> list[TripleItem]:
    """Every claim of the in-scope extraction results, sorted by document, then claim id."""
    wanted = set(languages)
    out: list[TripleItem] = []
    for result in extractions:
        if result.language not in wanted:
            continue
        mentions = {m.mention_id: m for m in result.mentions}
        for claim in result.claims:
            subject, obj = mentions[claim.subject_mention_id], mentions[claim.object_mention_id]
            out.append(TripleItem(
                triple_id=triple_id_for(result.document_version_id, result.extraction_run_id, claim.claim_candidate_id),
                document_version_id=result.document_version_id,
                extraction_run_id=result.extraction_run_id,
                claim_candidate_id=claim.claim_candidate_id,
                language=result.language,
                subject=subject.surface,
                subject_type=subject.entity_type,
                relation=relation_label(claim.predicate, claim.polarity),
                predicate=claim.predicate,
                polarity=claim.polarity,
                object=obj.surface,
                object_type=obj.entity_type,
            ))
    ids = [t.triple_id for t in out]
    if len(set(ids)) != len(ids):
        raise ValueError("the stream has the same claim of the same extraction run twice")
    return sorted(out, key=lambda t: (t.document_version_id, t.claim_candidate_id))


def extractor_models(extractions: Iterable[ExtractionResult], languages: Iterable[str] = ("vi",)) -> set[str]:
    wanted = set(languages)
    return {r.model_metadata.model_id for r in extractions if r.language in wanted}


def sample_documents(document_ids: Iterable[str], n: int | None, seed: str) -> list[str]:
    """`n` documents drawn at random with a fixed seed (all of them when `n` is None or not smaller)."""
    population = sorted(set(document_ids))
    if n is None or n >= len(population):
        return population
    return sorted(random.Random(stable_hash([seed, "documents"])).sample(population, n))


def triples_of(triples: Iterable[TripleItem], documents: Iterable[str]) -> list[TripleItem]:
    keep = set(documents)
    return [t for t in triples if t.document_version_id in keep]


def batches(triples: list[TripleItem], k: int) -> list[list[TripleItem]]:
    """The triples of each document in calls of at most k (document order, then extraction order)."""
    by_doc: dict[str, list[TripleItem]] = defaultdict(list)
    for t in triples:
        by_doc[t.document_version_id].append(t)
    out = []
    for doc in sorted(by_doc):
        items = by_doc[doc]
        out.extend(items[i:i + k] for i in range(0, len(items), k))
    return out
