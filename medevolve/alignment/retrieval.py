"""Stage 1 — candidate generation (§6.2): exact/alias, lexical (BM25 n-grams + Dice), embedding.

One `CandidateIndex` is built per batch over ONE MeSH snapshot and ONE KG revision (§16.4 note).
Every candidate keeps the provenance of each method/query/indexed surface that produced it
(§6.2 step 5). Methods are fused with reciprocal rank fusion, which orders candidates and is
stored as `retrieval_score`; it is not a probability and never decides a mapping (§11.3, §15.1).
"""

from __future__ import annotations

import heapq
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from medevolve.alignment.config import RetrievalConfig
from medevolve.alignment.embedding import Embedder, cosine_unit, unit
from medevolve.alignment.text import char_ngrams, dice, fold_accents, match_key
from medevolve.domain.hashing import stable_hash
from medevolve.domain.ports import AlignmentKGReader
from medevolve.domain.refs import concept_ref_from_uri
from medevolve.mesh.models import MeshConceptRelation, MeshRecordType
from medevolve.mesh.snapshot import MeshSnapshot

QueryOrigin = Literal["MENTION", "EXPANSION", "AGENT_SEARCH"]

_BM25_K1 = 1.2
_BM25_B = 0.75
# n-grams present in more than this share of indexed surfaces carry ~no signal; skip for speed.
_STOP_GRAM_DF_RATIO = 0.25


class EntryRole(StrEnum):
    """Where an indexed surface sits in its source vocabulary; drives the rule adjudicator."""

    RECORD_PREFERRED = "RECORD_PREFERRED"  # preferred term of the MeSH record
    PREFERRED_CONCEPT_TERM = "PREFERRED_CONCEPT_TERM"  # other term of the preferred concept
    SUBORDINATE_CONCEPT_TERM = "SUBORDINATE_CONCEPT_TERM"  # term of a narrower/broader/related concept
    LOCAL_ALIAS = "LOCAL_ALIAS"  # accepted local LexicalTerm DENOTES the target
    LOCAL_LABEL = "LOCAL_LABEL"  # preferred label of a local concept


_ROLE_ORDER = {role: i for i, role in enumerate(EntryRole)}


@dataclass(frozen=True)
class IndexEntry:
    entry_id: int
    target_uri: str
    surface: str
    key: str
    lang: str
    role: EntryRole
    concept_relation: MeshConceptRelation | None = None
    # LOCAL_ALIAS only: how many concepts the accepted term denotes (>1 = polysemous term).
    alias_targets: int = 1
    source: str = "NLM"


@dataclass(frozen=True)
class TargetInfo:
    """What the adjudicator may read about a candidate (§6.2 stage 2: name, definition, type, hierarchy)."""

    target_uri: str
    record_type: str
    label: str
    tree_numbers: tuple[str, ...] = ()
    scope_note: str | None = None
    parent_labels: tuple[str, ...] = ()
    status: str | None = None


@dataclass(frozen=True)
class Query:
    text: str
    origin: QueryOrigin = "MENTION"
    lang: str | None = None


@dataclass(frozen=True)
class MatchEvidence:
    method: str
    query: Query
    entry: IndexEntry
    score: float


@dataclass
class Candidate:
    target_uri: str
    info: TargetInfo
    method_scores: dict[str, float] = field(default_factory=dict)
    matches: list[MatchEvidence] = field(default_factory=list)
    fused_score: float = 0.0
    rank: int = 0

    @property
    def exact_matches(self) -> list[MatchEvidence]:
        return [m for m in self.matches if m.method == "exact_alias"]

    @property
    def methods(self) -> list[str]:
        return sorted(self.method_scores)

    @property
    def primary_method(self) -> str:
        if self.exact_matches:
            return "exact_alias"
        return max(self.method_scores, key=lambda m: (self.method_scores[m], m))

    @property
    def best_match(self) -> MatchEvidence:
        return min(
            self.matches,
            key=lambda m: (m.method != "exact_alias", -m.score, _ROLE_ORDER[m.entry.role], m.entry.entry_id),
        )


@dataclass(frozen=True)
class RetrievalTrace:
    """Logged per request (§19 M3: log top-k, model/prompt/snapshot)."""

    queries: tuple[Query, ...]
    hits_per_method: dict[str, int]
    candidate_uris: tuple[str, ...]


class CandidateIndex:
    def __init__(
        self,
        mesh: MeshSnapshot,
        kg: AlignmentKGReader,
        config: RetrievalConfig,
        *,
        embedder: Embedder | None = None,
    ):
        if "embedding" in config.methods and config.embedding.enabled and embedder is None:
            raise ValueError("embedding retrieval is enabled but no embedder was given")
        self.mesh = mesh
        self.kg = kg
        self.config = config
        self.embedder = embedder if ("embedding" in config.methods and config.embedding.enabled) else None
        self._entries: list[IndexEntry] = []
        self._info: dict[str, TargetInfo] = {}
        self._build_mesh()
        self._build_local()
        self.mesh_languages = frozenset(e.lang for e in self._entries if e.role not in (EntryRole.LOCAL_ALIAS, EntryRole.LOCAL_LABEL))

        self._by_key: dict[str, list[int]] = defaultdict(list)
        self._by_folded: dict[str, list[int]] = defaultdict(list)
        for e in self._entries:
            self._by_key[e.key].append(e.entry_id)
            self._by_folded[fold_accents(e.key)].append(e.entry_id)
        self._build_bm25()
        self._vectors: list[list[float]] | None = None

    # ---------------------------------------------------------------- build

    def _add(self, target_uri: str, surface: str, lang: str, role: EntryRole, **extra: Any) -> None:
        key = match_key(surface)
        if key:
            self._entries.append(IndexEntry(len(self._entries), target_uri, surface, key, lang, role, **extra))

    def _build_mesh(self) -> None:
        allowed = {MeshRecordType(t) for t in self.config.candidate_record_types}
        for record in self.mesh.records():
            if not record.active or record.record_type not in allowed:
                continue
            self._info[record.uri] = TargetInfo(
                target_uri=record.uri,
                record_type=record.record_type.value,
                label=record.preferred_label,
                tree_numbers=self.mesh.tree_numbers(record),
                scope_note=record.scope_note,
                parent_labels=tuple(p.preferred_label for p in self.mesh.parents(record)),
            )
            for concept in record.concepts:
                for term in concept.terms:
                    if concept.preferred:
                        role = EntryRole.RECORD_PREFERRED if term.record_preferred else EntryRole.PREFERRED_CONCEPT_TERM
                        self._add(record.uri, term.label, term.lang, role, source=term.source)
                    else:
                        self._add(
                            record.uri, term.label, term.lang, EntryRole.SUBORDINATE_CONCEPT_TERM,
                            concept_relation=concept.relation_to_preferred, source=term.source,
                        )

    def _build_local(self) -> None:
        statuses = set(self.config.local_concept_statuses)
        for lc in sorted(self.kg.all_local_concepts(), key=lambda c: c.local_concept_id):
            if lc.status not in statuses:
                continue
            label = lc.preferred_label or lc.label_norm
            self._info[lc.local_concept_id] = TargetInfo(
                target_uri=lc.local_concept_id, record_type="LOCAL_CONCEPT", label=label, status=lc.status
            )
            self._add(lc.local_concept_id, label, lc.language.value, EntryRole.LOCAL_LABEL, source="MEDEVOLVE")
        for term in sorted(self.kg.all_lexical_terms(), key=lambda t: t.term_id):
            targets = [r for r in term.denotes if self._uri_of(r) in self._info]
            for ref in targets:
                self._add(
                    self._uri_of(ref), term.surface_norm, term.language.value, EntryRole.LOCAL_ALIAS,
                    alias_targets=len(term.denotes), source="MEDEVOLVE",
                )

    @staticmethod
    def _uri_of(ref: Any) -> str:
        return ref.id  # MESH_RECORD ids are `mesh:<ID>`, local concepts `MEDE:LC:<UUID>`

    def _gram_key(self, key: str) -> str:
        return fold_accents(key) if self.config.lexical.accent_folding else key

    def _build_bm25(self) -> None:
        sizes = self.config.lexical.ngram_sizes
        self._docs: list[str] = sorted({e.key for e in self._entries})
        self._doc_grams: list[Counter[str]] = [char_ngrams(self._gram_key(k), sizes) for k in self._docs]
        postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for doc_id, grams in enumerate(self._doc_grams):
            for gram, tf in grams.items():
                postings[gram].append((doc_id, tf))
        self._postings = dict(postings)
        self._doc_len = [sum(g.values()) for g in self._doc_grams]
        self._avgdl = (sum(self._doc_len) / len(self._doc_len)) if self._doc_len else 1.0

    # --------------------------------------------------------------- public

    def identity(self) -> dict[str, Any]:
        """Part of the alignment key: same identity -> same candidate sets."""
        return {
            "mesh_snapshot_id": self.mesh.snapshot_id,
            "mesh_source_digest": self.mesh.manifest.source_digest,
            "kg_revision": self.kg.revision,
            "retrieval_config": stable_hash(self.config.model_dump(mode="json")),
            "embedder": self.embedder.identity() if self.embedder else None,
        }

    @property
    def active_methods(self) -> list[str]:
        methods = [m for m in self.config.methods if m != "embedding"]
        if self.embedder is not None:
            methods.append("embedding")
        return methods

    def info(self, target_uri: str) -> TargetInfo | None:
        return self._info.get(target_uri)

    def entries_for(self, target_uri: str) -> list[IndexEntry]:
        return [e for e in self._entries if e.target_uri == target_uri]

    def covers_language(self, lang: str) -> bool:
        """Does the official layer have terms in this language (e.g. a licensed translation)?"""
        return lang in self.mesh_languages

    def search(self, queries: list[Query]) -> tuple[list[Candidate], RetrievalTrace]:
        """All candidates found by any method for any query, fused and ranked (exact hits first-class)."""
        candidates: dict[str, Candidate] = {}
        ranked_lists: list[list[str]] = []
        hits: Counter[str] = Counter()
        for query in queries:
            qkey = match_key(query.text)
            if not qkey:
                continue
            for method, results in self._run_methods(query, qkey):
                hits[method] += len(results)
                order: list[str] = []
                for entry, score in results:
                    cand = candidates.get(entry.target_uri)
                    if cand is None:
                        cand = candidates[entry.target_uri] = Candidate(entry.target_uri, self._info[entry.target_uri])
                    cand.method_scores[method] = max(score, cand.method_scores.get(method, float("-inf")))
                    cand.matches.append(MatchEvidence(method, query, entry, score))
                    if entry.target_uri not in order:
                        order.append(entry.target_uri)
                ranked_lists.append(order)
        for order in ranked_lists:
            for rank, uri in enumerate(order, start=1):
                candidates[uri].fused_score += 1.0 / (self.config.rrf_k + rank)
        ranked = sorted(candidates.values(), key=lambda c: (-bool(c.exact_matches), -c.fused_score, c.target_uri))
        for i, cand in enumerate(ranked, start=1):
            cand.rank = i
            cand.fused_score = round(cand.fused_score, 6)
        trace = RetrievalTrace(tuple(queries), dict(hits), tuple(c.target_uri for c in ranked))
        return ranked, trace

    def shortlist(self, candidates: list[Candidate]) -> list[Candidate]:
        """What the adjudicator sees: every exact hit plus the best fused candidates up to the limit."""
        limit = self.config.max_candidates_for_adjudication
        exact = [c for c in candidates if c.exact_matches]
        rest = [c for c in candidates if not c.exact_matches][: max(0, limit - len(exact))]
        return exact + rest

    # -------------------------------------------------------------- methods

    def _run_methods(self, query: Query, qkey: str) -> list[tuple[str, list[tuple[IndexEntry, float]]]]:
        out = [("exact_alias", self._exact(qkey))]
        if "lexical" in self.config.methods:
            out.append(("lexical", self._lexical(qkey)))
        if self.embedder is not None:
            out.append(("embedding", self._embedding(query.text)))
        return out

    def _exact(self, qkey: str) -> list[tuple[IndexEntry, float]]:
        entries = [self._entries[i] for i in self._by_key.get(qkey, [])]
        entries.sort(key=lambda e: (_ROLE_ORDER[e.role], e.target_uri, e.entry_id))
        return [(e, 1.0) for e in entries]

    def _lexical(self, qkey: str) -> list[tuple[IndexEntry, float]]:
        lex = self.config.lexical
        scored: dict[str, float] = {}
        if lex.accent_folding:
            for i in self._by_folded.get(fold_accents(qkey), []):
                if self._entries[i].key != qkey:
                    scored[self._entries[i].key] = 1.0
        qgrams = char_ngrams(self._gram_key(qkey), lex.ngram_sizes)
        for doc_id, _ in self._bm25(qgrams, self.config.top_k_candidates * 3):
            key = self._docs[doc_id]
            if key == qkey or key in scored:
                continue
            sim = dice(qgrams, self._doc_grams[doc_id])
            if sim >= lex.min_similarity:
                scored[key] = round(sim, 6)
        best = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
        out: list[tuple[IndexEntry, float]] = []
        seen_targets: set[str] = set()
        for key, score in best:
            for i in sorted(self._by_key[key], key=lambda i: (_ROLE_ORDER[self._entries[i].role], i)):
                entry = self._entries[i]
                if entry.target_uri not in seen_targets:
                    seen_targets.add(entry.target_uri)
                    out.append((entry, score))
            if len(seen_targets) >= self.config.top_k_candidates:
                break
        return out

    def _bm25(self, qgrams: Counter[str], limit: int) -> list[tuple[int, float]]:
        n_docs = len(self._docs)
        scores: dict[int, float] = defaultdict(float)
        for gram, qtf in qgrams.items():
            postings = self._postings.get(gram)
            if not postings or (n_docs > 50 and len(postings) / n_docs > _STOP_GRAM_DF_RATIO):
                continue
            df = len(postings)
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            for doc_id, tf in postings:
                norm = tf + _BM25_K1 * (1 - _BM25_B + _BM25_B * self._doc_len[doc_id] / self._avgdl)
                scores[doc_id] += qtf * idf * tf * (_BM25_K1 + 1) / norm
        return heapq.nsmallest(limit, scores.items(), key=lambda kv: (-kv[1], self._docs[kv[0]]))

    def _embedding(self, text: str) -> list[tuple[IndexEntry, float]]:
        assert self.embedder is not None
        if self._vectors is None:
            surfaces = [e.surface for e in self._entries]
            self._vectors = [unit(v) for v in self.embedder.embed(surfaces)]
        qvec = unit(self.embedder.embed([text])[0])
        floor = self.config.embedding.min_cosine
        best_per_target: dict[str, tuple[IndexEntry, float]] = {}
        for entry, vec in zip(self._entries, self._vectors, strict=True):
            score = cosine_unit(qvec, vec)
            if score < floor:
                continue
            prev = best_per_target.get(entry.target_uri)
            if prev is None or score > prev[1]:
                best_per_target[entry.target_uri] = (entry, round(score, 6))
        ranked = sorted(best_per_target.values(), key=lambda es: (-es[1], es[0].target_uri))
        return ranked[: self.config.top_k_candidates]


def is_local_uri(uri: str) -> bool:
    return concept_ref_from_uri(uri).kind.value == "LOCAL_CONCEPT"
