"""Stage 1 — candidate generation (§6.2): exact/alias, lexical (BM25 n-grams + Dice), embedding.

One `CandidateIndex` is built per batch over ONE MeSH snapshot and ONE KG revision (§16.4 note);
its MeSH part is built once per snapshot and shared between revisions (`_MeshPart`).
Every candidate keeps the provenance of each method/query/indexed surface that produced it
(§6.2 step 5). Methods are fused with reciprocal rank fusion, which orders candidates and is
stored as `retrieval_score`; it is not a probability and never decides a mapping (§11.3, §15.1).

Language scope (local-layer-design.md §4–5): every search is scoped to the language of the ORIGINAL
mention, whatever language the queries are in (an agent may write English queries for a VI mention).
A VI mention reaches official MeSH terms in English (or in Vietnamese, if the snapshot has a licensed
translation), local aliases in Vietnamese and local concepts in Vietnamese — never a Chinese alias or a
Chinese local concept; ZH likewise. A mention in neither language only reaches the English MeSH side.
"""

from __future__ import annotations

import math
import weakref
from array import array
from collections import ChainMap, Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

import numpy as np

from medevolve.alignment.config import RetrievalConfig
from medevolve.alignment.embedding import Embedder, cosine_unit, unit
from medevolve.alignment.text import char_ngrams, dice, fold_accents, match_key
from medevolve.domain.hashing import stable_hash
from medevolve.domain.local_layer import local_language_allowed, official_term_allowed
from medevolve.domain.ports import AlignmentKGReader
from medevolve.domain.refs import concept_ref_from_uri
from medevolve.mesh.models import MeshConceptRelation, MeshRecordType
from medevolve.mesh.snapshot import MeshSnapshot

# TRANSLATION: English terms the query-translation step proposed for a vi/zh mention (never identity evidence).
QueryOrigin = Literal["MENTION", "EXPANSION", "AGENT_SEARCH", "TRANSLATION"]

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
    # Local concepts only: the language the concept was created from (vi / zh).
    language: str | None = None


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


class _MeshPart:
    """Index of the official MeSH layer: entries, exact keys and BM25 postings.

    Built once per (snapshot, retrieval config) and shared by every `CandidateIndex` of a run: the
    official layer does not change between KG revisions, and with SCRs it holds ~860k surfaces.
    Postings are compact arrays; n-gram counts of a surface are recomputed for the few hits that
    need them (Dice) instead of being stored per surface.
    """

    def __init__(self, mesh: MeshSnapshot, config: RetrievalConfig):
        self.entries: list[IndexEntry] = []
        self.info: dict[str, TargetInfo] = {}
        allowed = {MeshRecordType(t) for t in config.candidate_record_types}
        for record in mesh.records():
            if not record.active or record.record_type not in allowed:
                continue
            self.info[record.uri] = TargetInfo(
                target_uri=record.uri,
                record_type=record.record_type.value,
                label=record.preferred_label,
                tree_numbers=mesh.tree_numbers(record),
                scope_note=record.scope_note,
                parent_labels=tuple(p.preferred_label for p in mesh.parents(record)),
            )
            for concept in record.concepts:
                for term in concept.terms:
                    if concept.preferred:
                        role = EntryRole.RECORD_PREFERRED if term.record_preferred else EntryRole.PREFERRED_CONCEPT_TERM
                        _add_entry(self.entries, record.uri, term.label, term.lang, role, source=term.source)
                    else:
                        _add_entry(
                            self.entries, record.uri, term.label, term.lang, EntryRole.SUBORDINATE_CONCEPT_TERM,
                            concept_relation=concept.relation_to_preferred, source=term.source,
                        )
        self.languages = frozenset(e.lang for e in self.entries)
        by_key: dict[str, list[int]] = defaultdict(list)
        by_folded: dict[str, list[int]] = defaultdict(list)
        by_target: dict[str, list[int]] = defaultdict(list)
        for e in self.entries:
            by_key[e.key].append(e.entry_id)
            by_folded[fold_accents(e.key)].append(e.entry_id)
            by_target[e.target_uri].append(e.entry_id)
        self.by_key, self.by_folded, self.by_target = dict(by_key), dict(by_folded), dict(by_target)
        self.docs, self.doc_len, self.postings = _bm25_postings(sorted(self.by_key), config)
        self.doc_ids = {key: i for i, key in enumerate(self.docs)}
        self.total_len = sum(self.doc_len)


# One MeSH part per snapshot object (immutable) and retrieval config.
_MESH_PARTS: weakref.WeakKeyDictionary[MeshSnapshot, dict[str, _MeshPart]] = weakref.WeakKeyDictionary()


def _mesh_part(mesh: MeshSnapshot, config: RetrievalConfig) -> _MeshPart:
    by_config = _MESH_PARTS.setdefault(mesh, {})
    key = stable_hash(config.model_dump(mode="json"))
    if key not in by_config:
        by_config.clear()  # one config per snapshot at a time; a run uses a single policy
        by_config[key] = _MeshPart(mesh, config)
    return by_config[key]


def _add_entry(entries: list[IndexEntry], target_uri: str, surface: str, lang: str, role: EntryRole,
               *, offset: int = 0, **extra: Any) -> None:
    key = match_key(surface)
    if key:
        entries.append(IndexEntry(offset + len(entries), target_uri, surface, key, lang, role, **extra))


def _gram_key(key: str, config: RetrievalConfig) -> str:
    return fold_accents(key) if config.lexical.accent_folding else key


def _bm25_postings(
    docs: list[str], config: RetrievalConfig, *, offset: int = 0
) -> tuple[list[str], array, dict[str, tuple[array, array]]]:
    """Doc ids are `offset + position in docs`; postings per gram = (doc ids, term frequencies)."""
    sizes = config.lexical.ngram_sizes
    doc_len = array("I")
    ids: dict[str, array] = {}
    tfs: dict[str, array] = {}
    for doc_id, key in enumerate(docs, start=offset):
        grams = char_ngrams(_gram_key(key, config), sizes)
        doc_len.append(sum(grams.values()))
        for gram, tf in grams.items():
            if gram not in ids:
                ids[gram], tfs[gram] = array("I"), array("I")
            ids[gram].append(doc_id)
            tfs[gram].append(tf)
    return docs, doc_len, {gram: (ids[gram], tfs[gram]) for gram in ids}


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
        self._mesh = _mesh_part(mesh, config)
        self._local_entries: list[IndexEntry] = []
        self._local_info: dict[str, TargetInfo] = {}
        self._build_local()
        # Entry ids: MeSH entries first, then local ones (the order ties are broken in).
        self._entries: list[IndexEntry] = self._mesh.entries + self._local_entries
        self._info: Mapping[str, TargetInfo] = ChainMap(self._local_info, self._mesh.info)
        self.mesh_languages = self._mesh.languages

        self._local_by_key: dict[str, list[int]] = defaultdict(list)
        self._local_by_folded: dict[str, list[int]] = defaultdict(list)
        for e in self._local_entries:
            self._local_by_key[e.key].append(e.entry_id)
            self._local_by_folded[fold_accents(e.key)].append(e.entry_id)
        # BM25 over the union of distinct keys: a local key MeSH already has is the same document.
        local_docs = sorted(k for k in self._local_by_key if k not in self._mesh.doc_ids)
        _, self._local_doc_len, self._local_postings = _bm25_postings(local_docs, config, offset=len(self._mesh.docs))
        self._docs: list[str] = self._mesh.docs + local_docs
        self._n_docs = len(self._docs)
        total = self._mesh.total_len + sum(self._local_doc_len)
        self._avgdl = (total / self._n_docs) if self._n_docs else 1.0
        self._norm_add: Any = None  # BM25 length normalisation per doc, built on first use
        self._vectors: list[list[float]] | None = None

    # ---------------------------------------------------------------- build

    def _add(self, target_uri: str, surface: str, lang: str, role: EntryRole, **extra: Any) -> None:
        _add_entry(self._local_entries, target_uri, surface, lang, role, offset=len(self._mesh.entries), **extra)

    def _build_local(self) -> None:
        statuses = set(self.config.local_concept_statuses)
        for lc in sorted(self.kg.all_local_concepts(), key=lambda c: c.local_concept_id):
            if lc.status not in statuses:
                continue
            label = lc.preferred_label or lc.label_norm
            self._local_info[lc.local_concept_id] = TargetInfo(
                target_uri=lc.local_concept_id, record_type="LOCAL_CONCEPT", label=label, status=lc.status,
                language=lc.language.value,
            )
            self._add(lc.local_concept_id, label, lc.language.value, EntryRole.LOCAL_LABEL, source="MEDEVOLVE")
        for term in sorted(self.kg.all_lexical_terms(), key=lambda t: t.term_id):
            targets = [r for r in term.denotes if self._is_target(self._uri_of(r))]
            for ref in targets:
                self._add(
                    self._uri_of(ref), term.surface_norm, term.language.value, EntryRole.LOCAL_ALIAS,
                    alias_targets=len(term.denotes), source="MEDEVOLVE",
                )

    def _is_target(self, uri: str) -> bool:
        return uri in self._local_info or uri in self._mesh.info

    @staticmethod
    def _uri_of(ref: Any) -> str:
        return ref.id  # MESH_RECORD ids are `mesh:<ID>`, local concepts `MEDE:LC:<UUID>`

    def _gram_key(self, key: str) -> str:
        return _gram_key(key, self.config)

    def _ids_for_key(self, key: str) -> list[int]:
        return [*self._mesh.by_key.get(key, ()), *self._local_by_key.get(key, ())]

    def _ids_for_folded(self, folded: str) -> list[int]:
        return [*self._mesh.by_folded.get(folded, ()), *self._local_by_folded.get(folded, ())]

    # --------------------------------------------------------------- public

    def identity(self) -> dict[str, Any]:
        """Part of the alignment key: same identity -> same candidate sets."""
        return {
            "mesh_snapshot_id": self.mesh.snapshot_id,
            "mesh_source_digest": self.mesh.manifest.source_digest,
            "kg_revision": self.kg.revision,
            "retrieval_config": stable_hash(self.config.model_dump(mode="json")),
            "embedder": self.embedder.identity() if self.embedder else None,
            # Candidates are scoped to the mention's language (VI–EN/VI–VI/ZH–EN/ZH–ZH): stored
            # alignments made before the scope existed are not replayed.
            "language_scope": "local-layer-v1",
        }

    @property
    def active_methods(self) -> list[str]:
        methods = [m for m in self.config.methods if m != "embedding"]
        if self.embedder is not None:
            methods.append("embedding")
        return methods

    def info(self, target_uri: str) -> TargetInfo | None:
        return self._info.get(target_uri)

    def entry_allowed(self, entry: IndexEntry, mention_language: str | None) -> bool:
        """Language scope of one indexed surface for a mention in `mention_language`."""
        if entry.source != "MEDEVOLVE":
            return official_term_allowed(mention_language, entry.lang)
        if not local_language_allowed(mention_language, entry.lang):
            return False
        return self.target_allowed(entry.target_uri, mention_language)

    def target_allowed(self, target_uri: str, mention_language: str | None) -> bool:
        """MeSH targets are the EN side (always reachable); local concepts only from their language."""
        info = self._local_info.get(target_uri)
        return info is None or local_language_allowed(mention_language, info.language)

    def entries_for(self, target_uri: str, *, mention_language: str | None = None) -> list[IndexEntry]:
        """Indexed surfaces of a target; with `mention_language`, only those that mention may see."""
        entries = [self._entries[i] for i in self._mesh.by_target.get(target_uri, ())] + [
            e for e in self._local_entries if e.target_uri == target_uri]
        if mention_language is None:
            return entries
        return [e for e in entries if self.entry_allowed(e, mention_language)]

    def covers_language(self, lang: str) -> bool:
        """Does the official layer have terms in this language (e.g. a licensed translation)?"""
        return lang in self.mesh_languages

    def search(self, queries: list[Query], *, mention_language: str | None) -> tuple[list[Candidate], RetrievalTrace]:
        """All candidates found by any method for any query, fused and ranked (exact hits first-class).

        `mention_language` is the language of the original mention: it scopes every query, also the
        English ones an agent writes (local-layer-design.md §5)."""
        candidates: dict[str, Candidate] = {}
        ranked_lists: list[list[str]] = []
        hits: Counter[str] = Counter()

        def allow(entry: IndexEntry) -> bool:
            return self.entry_allowed(entry, mention_language)

        for query in queries:
            qkey = match_key(query.text)
            if not qkey:
                continue
            for method, results in self._run_methods(query, qkey, allow):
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

    def _run_methods(self, query: Query, qkey: str, allow: Any) -> list[tuple[str, list[tuple[IndexEntry, float]]]]:
        out = [("exact_alias", self._exact(qkey, allow))]
        if "lexical" in self.config.methods:
            out.append(("lexical", self._lexical(qkey, allow)))
        if self.embedder is not None:
            out.append(("embedding", self._embedding(query.text, allow)))
        return out

    def _exact(self, qkey: str, allow: Any) -> list[tuple[IndexEntry, float]]:
        entries = [e for e in (self._entries[i] for i in self._ids_for_key(qkey)) if allow(e)]
        entries.sort(key=lambda e: (_ROLE_ORDER[e.role], e.target_uri, e.entry_id))
        return [(e, 1.0) for e in entries]

    def _lexical(self, qkey: str, allow: Any) -> list[tuple[IndexEntry, float]]:
        lex = self.config.lexical
        scored: dict[str, float] = {}
        if lex.accent_folding:
            for i in self._ids_for_folded(fold_accents(qkey)):
                if self._entries[i].key != qkey and allow(self._entries[i]):
                    scored[self._entries[i].key] = 1.0
        qgrams = char_ngrams(self._gram_key(qkey), lex.ngram_sizes)
        for doc_id, _ in self._bm25(qgrams, self.config.top_k_candidates * 3):
            key = self._docs[doc_id]
            if key == qkey or key in scored:
                continue
            sim = dice(qgrams, char_ngrams(self._gram_key(key), lex.ngram_sizes))
            if sim >= lex.min_similarity:
                scored[key] = round(sim, 6)
        best = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
        out: list[tuple[IndexEntry, float]] = []
        seen_targets: set[str] = set()
        for key, score in best:
            for i in sorted(self._ids_for_key(key), key=lambda i: (_ROLE_ORDER[self._entries[i].role], i)):
                entry = self._entries[i]
                if not allow(entry):
                    continue
                if entry.target_uri not in seen_targets:
                    seen_targets.add(entry.target_uri)
                    out.append((entry, score))
            if len(seen_targets) >= self.config.top_k_candidates:
                break
        return out

    def _bm25(self, qgrams: Counter[str], limit: int) -> list[tuple[int, float]]:
        """BM25 over the char n-grams of the query; the `limit` best (doc id, score), by score then key.

        Vectorised with numpy (decision-log 2026-11-30). Each hit contributes the same float64 term as
        the former per-posting loop, ``qtf * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))``
        with the same operation order, and `np.bincount` adds the terms of a document in input order
        (grams in query order, MeSH layer before local, postings in order), so the scores are identical
        bit for bit. Doc keys are distinct, so (−score, key) orders the hits totally.
        """
        if limit <= 0:
            return []
        n_docs = self._n_docs
        norm_add = self._bm25_norm_add()
        layers = (self._mesh.postings, self._local_postings)
        ids_parts: list[Any] = []
        weight_parts: list[Any] = []
        for gram, qtf in qgrams.items():
            hits = [layer[gram] for layer in layers if gram in layer]
            df = sum(len(ids) for ids, _ in hits)
            if not df or (n_docs > 50 and df / n_docs > _STOP_GRAM_DF_RATIO):
                continue
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            scale = qtf * idf
            for ids, tfs in hits:
                doc_ids = np.frombuffer(ids, dtype=np.uint32)
                tf = np.frombuffer(tfs, dtype=np.uint32).astype(np.float64)
                ids_parts.append(doc_ids)
                weight_parts.append(scale * tf * (_BM25_K1 + 1) / (tf + norm_add[doc_ids]))
        if not ids_parts:
            return []
        all_ids = np.concatenate(ids_parts)
        scores = np.bincount(all_ids, weights=np.concatenate(weight_parts), minlength=n_docs)
        touched = np.flatnonzero(scores)  # every hit adds a positive term: touched docs = nonzero scores
        values = scores[touched]
        if len(touched) > limit:
            # Only scores >= the limit-th best can be selected.
            threshold = np.partition(values, len(values) - limit)[len(values) - limit]
            keep = values >= threshold
            touched, values = touched[keep], values[keep]
        docs = self._docs
        ranked = sorted(zip(touched.tolist(), values.tolist()), key=lambda kv: (-kv[1], docs[kv[0]]))
        return ranked[:limit]

    def _bm25_norm_add(self) -> Any:
        """Per document ``k1 * (1 - b + b * dl / avgdl)`` (float64), MeSH docs then local ones."""
        if self._norm_add is None:
            dl = np.concatenate([np.frombuffer(self._mesh.doc_len, dtype=np.uint32),
                                 np.frombuffer(self._local_doc_len, dtype=np.uint32)]).astype(np.float64)
            self._norm_add = _BM25_K1 * (1 - _BM25_B + _BM25_B * dl / self._avgdl)
        return self._norm_add

    def _embedding(self, text: str, allow: Any) -> list[tuple[IndexEntry, float]]:
        assert self.embedder is not None
        if self._vectors is None:
            surfaces = [e.surface for e in self._entries]
            self._vectors = [unit(v) for v in self.embedder.embed(surfaces)]
        qvec = unit(self.embedder.embed([text])[0])
        floor = self.config.embedding.min_cosine
        best_per_target: dict[str, tuple[IndexEntry, float]] = {}
        for entry, vec in zip(self._entries, self._vectors, strict=True):
            if not allow(entry):
                continue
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
