"""Context retrieval for a fact: MINE-2 over G_0 / G_T (BM25 + cosine, then two hops), and MINE-1 over one
article's own KG. No model call; embeddings are cached on disk."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, Sequence

from kg_eval.core.store import write_json
from kg_eval.coverage.graph import KGTriple, short_hash
from medevolve.llm import replace_file


class Embedder(Protocol):
    name: str

    def encode(self, texts: list[str]) -> Any:  # numpy array (n, d), rows L2-normalized
        ...


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str, batch_size: int = 256):
        from sentence_transformers import SentenceTransformer  # optional dependency (extra "eval")

        self.name, self.batch_size = model_name, batch_size
        self.model = SentenceTransformer(model_name, device="cpu")

    def encode(self, texts: list[str]) -> Any:
        return self.model.encode(texts, batch_size=self.batch_size, normalize_embeddings=True,
                                 convert_to_numpy=True, show_progress_bar=len(texts) > 5000)


class EmbeddingStore:
    """Embeddings of triple/fact texts, keyed by model + text hash, kept on disk between runs
    (`<dir>/<model slug>.npy` float16 + `.keys.json`)."""

    def __init__(self, directory: str | Path, embedder: Embedder):
        import numpy as np

        self.np = np
        self.embedder = embedder
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", embedder.name)
        self.directory = Path(directory)
        self.matrix_path = self.directory / f"{slug}.npy"
        self.keys_path = self.directory / f"{slug}.keys.json"
        self.index: dict[str, int] = {}
        self.matrix = None
        if self.matrix_path.exists() and self.keys_path.exists():
            keys = json.loads(self.keys_path.read_text(encoding="utf-8"))
            self.matrix = np.load(self.matrix_path)
            if len(keys) != len(self.matrix):
                raise ValueError(f"{self.matrix_path}: {len(self.matrix)} rows, {len(keys)} keys")
            self.index = {k: i for i, k in enumerate(keys)}

    def ensure(self, texts: Iterable[str], *, chunk: int = 50_000,
               on_progress: Callable[[int, int], None] | None = None) -> None:
        np = self.np
        missing = sorted({t for t in texts if short_hash(t) not in self.index})
        for start in range(0, len(missing), chunk):
            part = missing[start:start + chunk]
            vectors = np.asarray(self.embedder.encode(part), dtype=np.float16)
            keys = [short_hash(t) for t in part]
            base = 0 if self.matrix is None else len(self.matrix)
            self.matrix = vectors if self.matrix is None else np.concatenate([self.matrix, vectors])
            self.index.update({k: base + i for i, k in enumerate(keys)})
            self._save()
            if on_progress is not None:
                on_progress(start + len(part), len(missing))

    def _save(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        keys = [None] * len(self.index)
        for k, i in self.index.items():
            keys[i] = k
        tmp = self.matrix_path.with_name(self.matrix_path.stem + ".tmp.npy")
        self.np.save(tmp, self.matrix)
        replace_file(tmp, self.matrix_path)
        write_json(self.keys_path, keys)

    def rows(self, texts: Sequence[str]) -> Any:
        return self.matrix[[self.index[short_hash(t)] for t in texts]]


_TOKEN = re.compile(r"\w+")


def tokenize(text: str) -> list[str]:
    """Lower-cased word tokens (the KGGen code splits on whitespace; \\w+ also drops the punctuation that ends
    every serialized triple)."""
    return _TOKEN.findall(text.lower())


class GraphIndex:
    """G_0 ∪ G_T as one triple list with a membership mask per graph, a BM25 index, embeddings and a node →
    triples adjacency. Retrieval for one graph only sees that graph's triples (BM25 statistics included)."""

    def __init__(self, g0: list[KGTriple], gt: list[KGTriple], embeddings: Any, *, k1: float = 1.5, b: float = 0.75):
        import numpy as np

        self.np = np
        by_key: dict[str, int] = {}
        triples: list[KGTriple] = []
        for t in list(g0) + list(gt):
            if t.key not in by_key:
                by_key[t.key] = len(triples)
                triples.append(t)
        self.triples = triples
        n = len(triples)
        self.masks = {"G0": np.zeros(n, dtype=bool), "GT": np.zeros(n, dtype=bool)}
        for graph, items in (("G0", g0), ("GT", gt)):
            self.masks[graph][[by_key[t.key] for t in items]] = True
        self.added = self.masks["GT"] & ~self.masks["G0"]
        self.k1, self.b = k1, b

        # BM25 postings in CSR form: token id -> (triple index, term frequency)
        vocab: dict[str, int] = {}
        post_tok, post_doc, post_tf = [], [], []
        doc_len = np.zeros(n, dtype=np.float32)
        for i, t in enumerate(triples):
            tokens = tokenize(t.text)
            doc_len[i] = len(tokens)
            for tok, tf in Counter(tokens).items():
                post_tok.append(vocab.setdefault(tok, len(vocab)))
                post_doc.append(i)
                post_tf.append(tf)
        tok_arr = np.asarray(post_tok, dtype=np.int32)
        order = np.argsort(tok_arr, kind="stable")
        self.post_doc = np.asarray(post_doc, dtype=np.int32)[order]
        self.post_tf = np.asarray(post_tf, dtype=np.float32)[order]
        self.post_ptr = np.zeros(len(vocab) + 1, dtype=np.int64)
        np.add.at(self.post_ptr, tok_arr + 1, 1)
        self.post_ptr = np.cumsum(self.post_ptr)
        self.vocab, self.doc_len = vocab, doc_len

        # node -> incident triples
        nodes: dict[str, int] = {}
        edge_node, edge_doc = [], []
        for i, t in enumerate(triples):
            for node in (t.subject_id, t.object_id):
                edge_node.append(nodes.setdefault(node, len(nodes)))
                edge_doc.append(i)
        en = np.asarray(edge_node, dtype=np.int64)
        order = np.argsort(en, kind="stable")
        self.adj_doc = np.asarray(edge_doc, dtype=np.int64)[order]
        self.adj_ptr = np.zeros(len(nodes) + 1, dtype=np.int64)
        np.add.at(self.adj_ptr, en + 1, 1)
        self.adj_ptr = np.cumsum(self.adj_ptr)
        self.nodes = nodes
        self.subj_node = np.asarray([nodes[t.subject_id] for t in triples], dtype=np.int64)
        self.obj_node = np.asarray([nodes[t.object_id] for t in triples], dtype=np.int64)

        self.embeddings = embeddings  # (n, d) float16, row i = triples[i]
        if embeddings is not None and len(embeddings) != n:
            raise ValueError(f"{len(embeddings)} embeddings for {n} triples")

    def bm25(self, query: str, graph: str) -> Any:
        np = self.np
        mask = self.masks[graph]
        n_view = int(mask.sum())
        avgdl = float(self.doc_len[mask].mean()) if n_view else 1.0
        scores = np.zeros(len(self.triples), dtype=np.float32)
        for tok in tokenize(query):  # every occurrence counts, as in rank_bm25
            tid = self.vocab.get(tok)
            if tid is None:
                continue
            lo, hi = self.post_ptr[tid], self.post_ptr[tid + 1]
            docs, tfs = self.post_doc[lo:hi], self.post_tf[lo:hi]
            keep = mask[docs]
            df = int(keep.sum())
            if not df:
                continue
            docs, tfs = docs[keep], tfs[keep]
            idf = math.log((n_view - df + 0.5) / (df + 0.5) + 1.0)
            norm = self.k1 * (1 - self.b + self.b * self.doc_len[docs] / avgdl)
            scores[docs] += idf * tfs * (self.k1 + 1) / (tfs + norm)
        return scores

    def cosine(self, query_vector: Any, *, chunk: int = 200_000) -> Any:
        np = self.np
        q = np.asarray(query_vector, dtype=np.float32)
        out = np.empty(len(self.triples), dtype=np.float32)
        for start in range(0, len(self.triples), chunk):
            out[start:start + chunk] = self.embeddings[start:start + chunk].astype(np.float32) @ q
        return out

    def _incident(self, node_ids: Any) -> Any:
        np = self.np
        if len(node_ids) == 0:
            return np.zeros(0, dtype=np.int64)
        parts = [self.adj_doc[self.adj_ptr[n]:self.adj_ptr[n + 1]] for n in np.unique(node_ids)]
        return np.unique(np.concatenate(parts))

    def retrieve(self, query: str, query_vector: Any, graph: str, *, top_k: int, hop_k: int, hops: int,
                 bm25_weight: float) -> list[int]:
        """MINE-2: the top_k triples by fused score, then the hop_k best triples within `hops` hops of their nodes
        (top_k excluded). Fused score = w · BM25 / (the query's best BM25 in this graph) + (1 − w) · cosine."""
        np = self.np
        mask = self.masks[graph]
        bm25 = self.bm25(query, graph)
        best = float(bm25[mask].max()) if mask.any() else 0.0
        fused = (1 - bm25_weight) * self.cosine(query_vector)
        if best > 0:
            fused += bm25_weight * bm25 / best
        fused = np.where(mask, fused, -np.inf)
        k = min(top_k, int(mask.sum()))
        top = np.argpartition(-fused, k - 1)[:k] if k else np.zeros(0, dtype=np.int64)
        top = top[np.argsort(-fused[top], kind="stable")]
        seeds = np.concatenate([self.subj_node[top], self.obj_node[top]])
        near = self._incident(seeds)
        if hops >= 2:
            near = np.union1d(near, self._incident(np.concatenate([self.subj_node[near], self.obj_node[near]])))
        near = near[mask[near]]
        near = np.setdiff1d(near, top)
        if hop_k and len(near):
            j = min(hop_k, len(near))
            pick = near[np.argpartition(-fused[near], j - 1)[:j]]
            pick = pick[np.argsort(-fused[pick], kind="stable")]
        else:
            pick = np.zeros(0, dtype=np.int64)
        return [int(i) for i in top] + [int(i) for i in pick]

    def context(self, indices: list[int]) -> dict[str, Any]:
        return {"triples": [self.triples[i].text for i in indices], "keys": [self.triples[i].key for i in indices],
                "added": [bool(self.added[i]) for i in indices]}


def mine1_context(triples: list[KGTriple], fact_vector: Any, node_vectors: dict[str, Any], *,
                  top_k_nodes: int = 8, depth: int = 2) -> dict[str, Any]:
    """KGGen `retrieve` + `retrieve_context`: the top_k nodes by cosine to the fact, then every edge of each such
    node (depth 1) and of its direct neighbours (depth 2), "s rel o." lines without repeats. Order: seed by rank,
    then the article's triple order (KGGen joins a set, so its order is arbitrary)."""
    import numpy as np

    nodes = sorted({n for t in triples for n in (t.subject_id, t.object_id)})
    if not nodes:
        return {"triples": [], "keys": [], "added": []}
    q = np.asarray(fact_vector, dtype=np.float32)
    sims = [(float(np.asarray(node_vectors[n], dtype=np.float32) @ q), n) for n in nodes]
    seeds = [n for _, n in sorted(sims, key=lambda x: (-x[0], x[1]))[:top_k_nodes]]
    incident: dict[str, list[int]] = defaultdict(list)
    for i, t in enumerate(triples):
        incident[t.subject_id].append(i)
        if t.object_id != t.subject_id:
            incident[t.object_id].append(i)
    picked: list[int] = []
    seen: set[int] = set()

    def add(node: str) -> None:
        for i in incident[node]:
            if i not in seen:
                seen.add(i)
                picked.append(i)

    for seed in seeds:
        add(seed)
        if depth >= 2:
            for i in list(incident[seed]):
                t = triples[i]
                add(t.object_id if t.subject_id == seed else t.subject_id)
    texts, keys = [], []
    for i in picked:
        if triples[i].text not in texts:
            texts.append(triples[i].text)
            keys.append(triples[i].key)
    return {"triples": texts, "keys": keys, "added": [False] * len(texts)}
