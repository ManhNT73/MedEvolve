"""Coverage of a KG update following MINE (KGGen: Mo et al., arXiv 2502.09956 v2, §5 and Appendix B;
code github.com/stair-lab/kg-gen, experiments/MINE). Protocol: docs/coverage-evaluation.md.

The paper's definition: coverage is the proportion of previously unrepresented medical facts, from a
reference set built from sampled source documents, that the update recovers.

MINE-1, kept as is:
- An LLM extracts 15 facts per article with MINE's prompt (Appendix B, verbatim).
- Each fact is checked against the KG: a context of KG triples is retrieved for the fact, and an LLM
  judge answers 1 if the fact can be deduced from the context, else 0 (MINE's evaluator prompt, verbatim).
- The score is the share of facts scored 1 in each article, averaged over the articles.

Changes needed for MedEvolve (each one in docs/coverage-evaluation.md §2):
- Previously unrepresented: every fact is first checked against G_0 (the KG before the update). The facts
  a judge scores 1 on G_0 leave that judge's denominator. The rest (R_new) are checked against G_T, and
  coverage is the share of R_new scored 1 on G_T.
- Retrieval: G_0/G_T is one KG aggregated from many sources (MeSH + VietMedKG, ~10^6 triples, hub nodes
  with thousands of edges), the setting of MINE-2, not MINE-1's per-article KG. So the context is MINE-2's:
  the 10 triples with the best fused score (BM25 and cosine weighted equally), then the 10 best triples
  within two hops of their nodes. MINE-1's "all nodes within two relations of the top 8 nodes" would be
  tens of thousands of triples here.
- Embedding: MINE uses all-MiniLM-L6-v2 (English). The facts and the local layer are Vietnamese and MeSH is
  English, so a multilingual model of the same library is used (config `retrieval.embedding_model`).
- Batching: MINE sends one fact per call. Here `facts_per_call` facts go in one call, each with its own
  context, and the answer is one 0/1 per item joined by ' $ '.
- The fact prompt gets one line asking for the text's language, and both prompts get the line that the
  inputs are data, not instructions (CLAUDE.md prompt-injection rule).
"""

from __future__ import annotations

import ast
import csv
import json
import math
import random
import re
from collections import Counter, defaultdict
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Protocol, Sequence

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.evaluation.relation_review import cohen_kappa
from medevolve.evaluation.triple_quality import (
    _THINK,
    HUMAN,
    STOP_HTTP_STATUSES,
    FatalJudgeError,
    JudgeEndpoint,
    relation_label,
)
from medevolve.llm import ChatClient, RequestCapExceeded, ResponseCache

PROMPT_DIR = Path(__file__).parent / "prompts"
GRAPHS = ("G0", "GT")
SEPARATOR = " $ "


# --------------------------------------------------------------------------- config


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    embedding_model: str = Field(min_length=1)
    top_k: int = Field(default=10, ge=1)
    hop_k: int = Field(default=10, ge=0)
    hops: int = Field(default=2, ge=1, le=2)
    bm25_weight: float = Field(default=0.5, ge=0, le=1)
    bm25_k1: float = Field(default=1.5, gt=0)
    bm25_b: float = Field(default=0.75, ge=0, le=1)
    embed_batch_size: int = Field(default=256, ge=1)
    mesh_entry_terms: bool = True
    mesh_scr: bool = True


class Mine1Config(BaseModel):
    """MINE-1 on one article's own KG (the Module 2 triples of that document). KGGen code
    (`kg_gen.py` `retrieve`/`retrieve_context`): the k = 8 nodes most similar to the fact, then the edges of
    those nodes and of their direct neighbours."""

    model_config = ConfigDict(extra="forbid")

    top_k_nodes: int = Field(default=8, ge=1)
    depth: int = Field(default=2, ge=1, le=2)
    # The document's KG also holds Module 2's descriptions, as "<subject> HAS_<TYPE> <text>" triples (the
    # projection of G_0/G_T). False = claims only (the triples the precision protocol scores), as first run.
    include_descriptions: bool = False

    def identity(self) -> dict[str, Any]:
        """What contexts_m2.json records and checks; the claims-only default keeps the first run's form."""
        return self.model_dump(exclude={"include_descriptions"} if not self.include_descriptions else None)


class CoverageEvalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eval_version: str = Field(min_length=1)
    languages: list[str] = Field(default_factory=lambda: ["vi"], min_length=1)
    seed: str = Field(min_length=1)
    facts_per_document: int = Field(default=15, ge=1)
    # None = exactly facts_per_document (MINE). Set for a prompt that asks for "up to N" facts
    # (scoped7-facts-v1: only facts one of the 7 v1 relations can state; an article may have fewer).
    facts_min_per_document: int | None = Field(default=None, ge=0)
    facts_prompt_version: str = "mine-facts-v1"
    judge_prompt_version: str = "mine-judge-v1"
    facts_per_call: int = Field(default=5, ge=1)
    generator: JudgeEndpoint
    judges: list[JudgeEndpoint] = Field(min_length=1)
    retrieval: RetrievalConfig
    mine1: Mine1Config = Field(default_factory=Mine1Config)

    @model_validator(mode="after")
    def unique_judges(self):
        names = [j.name for j in self.judges]
        if len(set(names)) != len(names):
            raise ValueError("judge names must be unique")
        if HUMAN in names:
            raise ValueError(f"judge name {HUMAN!r} is reserved for the human rater")
        return self


def load_config(path: str | Path) -> CoverageEvalConfig:
    return CoverageEvalConfig.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def load_prompt(version: str) -> str:
    path = PROMPT_DIR / f"{version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown prompt version {version!r}")
    return path.read_text(encoding="utf-8")


def _call(endpoint: JudgeEndpoint, client: ChatClient, messages: list[dict[str, str]]) -> tuple[str, str | None] | str:
    """(text, model_version), or an error code. Stop conditions raise FatalJudgeError."""
    try:
        completion = client.complete(model=endpoint.model, messages=messages, temperature=endpoint.temperature,
                                     max_tokens=endpoint.max_output_tokens)
    except RequestCapExceeded as exc:
        raise FatalJudgeError(str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in STOP_HTTP_STATUSES:
            raise FatalJudgeError(f"{endpoint.name}: HTTP {exc.response.status_code}") from exc
        return f"UNAVAILABLE:HTTP_{exc.response.status_code}"
    except Exception as exc:  # timeout, connection error, malformed body
        return f"UNAVAILABLE:{type(exc).__name__}"
    return completion.text, completion.model_version


def run_parallel(fn: Callable[[Any], Any], items: Sequence[Any], *, workers: int = 1,
                 on_result: Callable[[Any], None] | None = None) -> list[Any]:
    """fn over items, results in item order. `on_result` runs in the calling thread after each item.
    FatalJudgeError propagates once the calls in flight are done; calls not yet started are cancelled."""
    done: dict[int, Any] = {}

    def finish(i: int, result: Any) -> None:
        done[i] = result
        if on_result is not None:
            on_result(result)

    if workers <= 1:
        for i, item in enumerate(items):
            finish(i, fn(item))
    else:
        fatal: FatalJudgeError | None = None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fn, item): i for i, item in enumerate(items)}
            for future in as_completed(futures):
                try:
                    finish(futures[future], future.result())
                except FatalJudgeError as exc:
                    if fatal is None:
                        fatal = exc
                        for f in futures:
                            f.cancel()
                except CancelledError:
                    pass
        if fatal is not None:
            raise fatal
    return [done[i] for i in sorted(done)]


# --------------------------------------------------------------------------- reference facts


class FactItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str
    document_version_id: str
    no: int = Field(ge=1)
    text: str = Field(min_length=1)


def fact_id_for(document_version_id: str, no: int, text: str) -> str:
    return "F-" + stable_hash([document_version_id, no, text])[:16]


_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def parse_facts(raw: str, n: int, min_n: int | None = None) -> list[str] | str:
    """The first n facts of MINE's answer `[ "info1", ..., "info15" ]`, or an error code. The list may be
    JSON or a Python literal, inside a code fence or after other text. Blank and repeated facts are dropped;
    fewer than min_n facts (default n) is an error (a longer list keeps its first n)."""
    text = _FENCE.sub("", _THINK.sub("", raw).strip()).strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return "FACTS_NOT_A_LIST"
    body = text[start:end + 1]
    value: Any = None
    for parse in (json.loads, ast.literal_eval):
        try:
            value = parse(body)
            break
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            continue
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return "FACTS_NOT_A_LIST"
    facts: list[str] = []
    for v in value:
        v = " ".join(v.split())
        if v and v not in facts:
            facts.append(v)
    if len(facts) < (n if min_n is None else min_n):
        return "FACT_COUNT_SHORT"
    return facts[:n]


class FactGenerator:
    def __init__(self, endpoint: JudgeEndpoint, client: ChatClient | None, cache: ResponseCache, *,
                 prompt_version: str, n: int, min_n: int | None = None,
                 on_reject: Callable[[dict[str, Any]], None] | None = None):
        self.endpoint, self.client, self.cache, self.n, self.on_reject = endpoint, client, cache, n, on_reject
        self.min_n = min_n
        self.prompt_version = prompt_version
        self.prompt = load_prompt(prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)

    def identity(self) -> dict[str, Any]:
        identity = {"task": "mine-facts", **self.endpoint.identity(), "prompt_version": self.prompt_version,
                    "prompt_hash": self.prompt_hash, "n": self.n}
        if self.min_n is not None:  # absent when unset: the MINE runs keep their cache keys
            identity["min_n"] = self.min_n
        return identity

    def messages(self, document_text: str) -> list[dict[str, str]]:
        return [{"role": "user", "content": self.prompt.rstrip() + "\n\n" + document_text.strip()}]

    def cache_key(self, document_text: str) -> str:
        return stable_hash({**self.identity(), "document_sha256": sha256_hex(document_text)})

    def is_cached(self, document_text: str) -> bool:
        return self.cache.get(self.cache_key(document_text)) is not None

    def generate(self, document_version_id: str, document_text: str) -> dict[str, Any]:
        """{"document_version_id", "status": OK|ERROR, "facts": [FactItem...], "error", "cached", "model_version"}"""
        key = self.cache_key(document_text)
        raw = self.cache.get(key)
        cached, model_version = raw is not None, None
        out: dict[str, Any] = {"document_version_id": document_version_id, "facts": [], "error": None,
                               "cached": cached, "model_version": None}
        if raw is None:
            if self.client is None:
                return {**out, "status": "ERROR", "error": "NO_CLIENT"}
            answer = _call(self.endpoint, self.client, self.messages(document_text))
            if isinstance(answer, str):
                return {**out, "status": "ERROR", "error": answer}
            raw, model_version = answer
        parsed = parse_facts(raw, self.n, self.min_n)
        if isinstance(parsed, str):
            if self.on_reject is not None and not cached:
                self.on_reject({"step": "facts", "document_version_id": document_version_id, "error": parsed,
                                "model_version": model_version, "raw": raw})
            return {**out, "status": "ERROR", "error": parsed, "model_version": model_version}
        if not cached:
            self.cache.put(key, raw)
        facts = [FactItem(fact_id=fact_id_for(document_version_id, i, t), document_version_id=document_version_id,
                          no=i, text=t) for i, t in enumerate(parsed, start=1)]
        return {**out, "status": "OK", "facts": facts, "model_version": model_version}


def load_facts(path: str | Path) -> tuple[list[FactItem], dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return [], {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return [FactItem.model_validate(f) for f in data["facts"]], data


def save_json(path: str | Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


# Optional manual check of the facts (MINE: "We manually verify that the 15 facts are accurate and
# contained in the article"). A fact marked keep=0 leaves every denominator.
FACT_SHEET_COLUMNS = ["doc", "no", "fact_id", "fact", "keep", "note"]


def export_fact_sheet(directory: str | Path, facts: list[FactItem], texts: dict[str, str]) -> dict[str, Any]:
    directory = Path(directory)
    (directory / "documents").mkdir(parents=True, exist_ok=True)
    docs = sorted({f.document_version_id for f in facts})
    labels = {doc: f"D{i:02d}" for i, doc in enumerate(docs, start=1)}
    for doc in docs:
        (directory / "documents" / f"{labels[doc]}.txt").write_text(texts[doc], encoding="utf-8")
    with (directory / "facts.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FACT_SHEET_COLUMNS)
        writer.writeheader()
        for f in sorted(facts, key=lambda f: (labels[f.document_version_id], f.no)):
            writer.writerow({"doc": labels[f.document_version_id], "no": f.no, "fact_id": f.fact_id, "fact": f.text,
                             "keep": "", "note": ""})
    manifest = {"documents": {label: doc for doc, label in labels.items()}, "facts": len(facts)}
    save_json(directory / "manifest.json", manifest)
    return manifest


def import_fact_sheet(path: str | Path, known_ids: Iterable[str]) -> dict[str, bool]:
    """{fact_id: keep} for the rows with keep 1 or 0 (blank = not checked)."""
    known, out = set(known_ids), {}
    with Path(path).open(encoding="utf-8-sig", newline="") as fh:
        for line_no, row in enumerate(csv.DictReader(fh), start=2):
            fid = (row.get("fact_id") or "").strip()
            if fid not in known:
                raise ValueError(f"line {line_no}: unknown fact_id {fid!r}")
            keep = (row.get("keep") or "").strip()
            if keep not in ("", "0", "1"):
                raise ValueError(f"line {line_no}: keep must be 1, 0 or blank, got {keep!r}")
            if keep:
                out[fid] = keep == "1"
    return out


# --------------------------------------------------------------------------- KG as triples


@dataclass(frozen=True)
class KGTriple:
    subject_id: str
    subject: str
    relation: str
    object_id: str
    object: str

    @property
    def key(self) -> str:
        return f"{self.subject_id}|{self.relation}|{self.object_id}"

    @property
    def text(self) -> str:
        """KGGen's serialization: f"{node} {rel} {neighbor}." (no second period after a text that ends one)."""
        text = f"{self.subject} {self.relation} {self.object}"
        return text if text.endswith((".", "!", "?", "。")) else text + "."


CONCEPT_RELATION_NAMES = {"NARROWER": "NARROWER_THAN", "BROADER": "BROADER_THAN", "RELATED": "RELATED_TO"}
MESH_CONCEPT_RELATION_NAMES = {"NRW": "NARROWER_THAN", "BRD": "BROADER_THAN", "REL": "RELATED_TO"}


def _short_hash(text: str) -> str:
    return sha256_hex(text)[:16]


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def text_node_id(text: str) -> str:
    return "text:" + _short_hash(_one_line(text))


def term_node_id(surface: str) -> str:
    return "term:" + _one_line(surface).casefold()


def local_layer_triples(layer: dict[str, Any], mesh_label: Callable[[str], str | None]) -> tuple[list[KGTriple], Counter]:
    """The local layer (KG fixture format, `local_layer.json`) as triples. Concepts are named by their
    preferred label, MeSH records by theirs; description texts and alias surfaces are nodes of their own."""
    labels = {c["local_concept_id"]: c["preferred_label"] for c in layer.get("local_concepts", [])}
    unknown: Counter = Counter()

    def label(node_id: str) -> str:
        if node_id in labels:
            return labels[node_id]
        found = mesh_label(node_id)
        if found is None:
            unknown[node_id.split(":")[0]] += 1
            return node_id
        return found

    out: list[KGTriple] = []
    counts: Counter = Counter()
    for c in layer.get("claims", []):
        out.append(KGTriple(c["subject"], label(c["subject"]), relation_label(c["predicate"], c.get("polarity", "POSITIVE")),
                            c["object"], label(c["object"])))
        counts["claim"] += 1
    for d in layer.get("descriptions", []):
        text = _one_line(d["text"])
        out.append(KGTriple(d["target"], label(d["target"]), f"HAS_{d.get('description_type') or 'DESCRIPTION'}",
                            text_node_id(text), text))
        counts["description"] += 1
    for t in layer.get("lexical_terms", []):
        for target in t.get("denotes", []):
            out.append(KGTriple(target, label(target), "ALSO_CALLED", term_node_id(t["surface"]), _one_line(t["surface"])))
            counts["lexical_term"] += 1
    for r in layer.get("concept_relations", []):
        out.append(KGTriple(r["source"], label(r["source"]), CONCEPT_RELATION_NAMES.get(r["relation"], r["relation"]),
                            r["target"], label(r["target"])))
        counts["concept_relation"] += 1
    if unknown:
        counts.update({f"unknown_node:{k}": v for k, v in unknown.items()})
    return out, counts


def referenced_mesh_ids(layer: dict[str, Any]) -> set[str]:
    """`mesh:<UI>` node ids the local layer points to."""
    refs: set[str] = set()
    for c in layer.get("claims", []):
        refs.update(x for x in (c["subject"], c["object"]) if x.startswith("mesh:"))
    refs.update(d["target"] for d in layer.get("descriptions", []) if d["target"].startswith("mesh:"))
    refs.update(t for term in layer.get("lexical_terms", []) for t in term.get("denotes", []) if t.startswith("mesh:"))
    refs.update(r["target"] for r in layer.get("concept_relations", []) if r["target"].startswith("mesh:"))
    return refs


def scr_names(supplemental_xml: str | Path, wanted: set[str]) -> dict[str, str]:
    """{`mesh:<UI>`: name} for the wanted SCRs, streamed from the NLM supplemental XML (used when SCRs are not
    part of the triples but the local layer points to a few of them)."""
    from lxml import etree

    out: dict[str, str] = {}
    if not wanted:
        return out
    for _, el in etree.iterparse(str(supplemental_xml), tag="SupplementalRecord"):
        ui = "mesh:" + (el.findtext("SupplementalRecordUI") or "").strip()
        if ui in wanted:
            out[ui] = (el.findtext("SupplementalRecordName/String") or "").strip()
        el.clear()
        while el.getprevious() is not None:
            del el.getparent()[0]
    return out


def mesh_triples(snapshot: Any, *, entry_terms: bool = True, scr: bool = True) -> tuple[list[KGTriple], Counter]:
    """Official MeSH as triples: tree parents, SCR HeadingMappedTo, scope notes and (optionally) terms."""
    out: list[KGTriple] = []
    counts: Counter = Counter()
    for rec in snapshot.records():
        is_scr = rec.record_type.value == "SCR"
        if is_scr and not scr:
            continue
        name = rec.preferred_label
        if is_scr:
            for uri in rec.mapped_to:
                heading = snapshot.get(uri)
                if heading is not None:
                    out.append(KGTriple(rec.uri, name, "MAPPED_TO_HEADING", heading.uri, heading.preferred_label))
                    counts["mesh_mapped_to"] += 1
        else:
            for parent in snapshot.parents(rec):
                out.append(KGTriple(rec.uri, name, "NARROWER_THAN", parent.uri, parent.preferred_label))
                counts["mesh_tree_parent"] += 1
        if rec.scope_note:
            note = _one_line(rec.scope_note)
            out.append(KGTriple(rec.uri, name, "HAS_SCOPE_NOTE", text_node_id(note), note))
            counts["mesh_scope_note"] += 1
        if entry_terms:
            seen = {name.casefold()}
            for concept in rec.concepts:
                relation = ("ALSO_CALLED" if concept.preferred or concept.relation_to_preferred is None
                            else MESH_CONCEPT_RELATION_NAMES[concept.relation_to_preferred.value])
                for term in concept.terms:
                    if term.label.casefold() in seen:
                        continue
                    seen.add(term.label.casefold())
                    if relation == "ALSO_CALLED":
                        out.append(KGTriple(rec.uri, name, relation, term_node_id(term.label), term.label))
                    else:  # the non-preferred concept's term is narrower/broader/related to the record
                        out.append(KGTriple(term_node_id(term.label), term.label, relation, rec.uri, name))
                    counts["mesh_term"] += 1
    return out, counts


# --------------------------------------------------------------------------- retrieval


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

    def ensure(self, texts: Iterable[str], *, chunk: int = 50_000, on_progress: Callable[[int, int], None] | None = None) -> None:
        np = self.np
        missing = sorted({t for t in texts if _short_hash(t) not in self.index})
        for start in range(0, len(missing), chunk):
            part = missing[start:start + chunk]
            vectors = np.asarray(self.embedder.encode(part), dtype=np.float16)
            keys = [_short_hash(t) for t in part]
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
        tmp.replace(self.matrix_path)
        save_json(self.keys_path, keys)

    def rows(self, texts: Sequence[str]) -> Any:
        return self.matrix[[self.index[_short_hash(t)] for t in texts]]


_TOKEN = re.compile(r"\w+")


def tokenize(text: str) -> list[str]:
    """Lower-cased word tokens (the KGGen code splits on whitespace; \\w+ also drops the punctuation that
    ends every serialized triple)."""
    return _TOKEN.findall(text.lower())


class GraphIndex:
    """G_0 ∪ G_T as one triple list with a membership mask per graph, a BM25 index, embeddings and a
    node → triples adjacency. Retrieval for one graph only sees that graph's triples (BM25 statistics
    included)."""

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
        """MINE-2: the top_k triples by fused score, then the hop_k best triples within `hops` hops of their
        nodes (top_k excluded). Fused score = w * BM25 / (the query's best BM25 in this graph) + (1 - w) * cosine."""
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


# --------------------------------------------------------------------------- MINE-1 on Module 2's output


def article_node_id(surface: str) -> str:
    """KGGen's nodes are entity strings: mentions with the same surface are one node."""
    return "m2:" + _one_line(surface).casefold()


def module2_triples(extractions: Iterable[Any], languages: Iterable[str] = ("vi",), *,
                    descriptions: bool = False) -> dict[str, list[KGTriple]]:
    """{document: its Module 2 claims as triples} (the triples the precision protocol scores), then, with
    `descriptions`, its descriptions as "<subject surface> HAS_<TYPE> <text>" (text = a node of its own, as in
    `local_layer_triples`). The precision protocol (`triple_quality.extract_triples`) is not changed."""
    from medevolve.evaluation.triple_quality import extract_triples

    extractions = list(extractions)
    out: dict[str, list[KGTriple]] = defaultdict(list)
    for t in extract_triples(extractions, languages):
        out[t.document_version_id].append(KGTriple(article_node_id(t.subject), _one_line(t.subject), t.relation,
                                                   article_node_id(t.object), _one_line(t.object)))
    if descriptions:
        wanted = set(languages)
        for result in sorted(extractions, key=lambda r: r.document_version_id):
            if result.language not in wanted:
                continue
            surfaces = {m.mention_id: m.surface for m in result.mentions}
            for d in sorted(result.descriptions, key=lambda d: d.description_candidate_id):
                subject, text = surfaces[d.subject_mention_id], _one_line(d.text)
                out[result.document_version_id].append(KGTriple(
                    article_node_id(subject), _one_line(subject), f"HAS_{d.description_type or 'DESCRIPTION'}",
                    text_node_id(text), text))
    return dict(out)


def mine1_context(triples: list[KGTriple], fact_vector: Any, node_vectors: dict[str, Any], *,
                  top_k_nodes: int = 8, depth: int = 2) -> dict[str, Any]:
    """KGGen `retrieve` + `retrieve_context`: the top_k nodes by cosine to the fact, then every edge of each
    such node (depth 1) and of its direct neighbours (depth 2), "s rel o." lines without repeats. Order: seed
    by rank, then the article's triple order (KGGen joins a set, so its order is arbitrary)."""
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


def mine1_report(facts: list[FactItem], rows: dict[str, FactJudgement]) -> dict[str, Any]:
    """One rater on M2: MINE-1's score (per-document share of facts scored 1, averaged over documents) and
    the funnel over this rater's R_new: is a new fact in Module 2's output (M2) and in G_T?"""
    by_doc: dict[str, list[int]] = defaultdict(list)
    for f in facts:
        s = _ok(rows, f"M2:{f.fact_id}")
        if s is not None:
            by_doc[f.document_version_id].append(s)
    scored = sum(len(v) for v in by_doc.values())
    ones = sum(sum(v) for v in by_doc.values())
    funnel: Counter = Counter()
    for f in facts:
        if _ok(rows, f"G0:{f.fact_id}") != 0:
            continue
        m2, gt = _ok(rows, f"M2:{f.fact_id}"), _ok(rows, f"GT:{f.fact_id}")
        if m2 is None or gt is None:
            funnel["incomplete"] += 1
            continue
        funnel[("extracted" if m2 else "not_extracted") + ("_in_kg" if gt else "_not_in_kg")] += 1
    r_new = sum(v for k, v in funnel.items() if k != "incomplete")
    return {
        "scored": scored,
        "errors": sum(1 for f in facts if rows.get(f"M2:{f.fact_id}") is not None and _ok(rows, f"M2:{f.fact_id}") is None),
        "mine1_micro": _pct(ones, scored),
        "mine1_macro": round(sum(100 * sum(v) / len(v) for v in by_doc.values()) / len(by_doc), 2) if by_doc else None,
        "per_document": {d: {"facts": len(v), "recovered": sum(v)} for d, v in sorted(by_doc.items())},
        "r_new_funnel": {"r_new": r_new, **{k: funnel.get(k, 0) for k in (
            "extracted_in_kg", "extracted_not_in_kg", "not_extracted_in_kg", "not_extracted_not_in_kg", "incomplete")}},
        "r_new_extracted_pct": _pct(funnel["extracted_in_kg"] + funnel["extracted_not_in_kg"], r_new),
        "extracted_kept_in_kg_pct": _pct(funnel["extracted_in_kg"], funnel["extracted_in_kg"] + funnel["extracted_not_in_kg"]),
    }


# --------------------------------------------------------------------------- judging


class FactJudgement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact_id: str
    graph: Literal["G0", "GT", "M2"]  # M2 = the document's own Module 2 triples (MINE-1 as published)
    rater: str
    status: Literal["OK", "ERROR"]
    score: int | None = Field(default=None, ge=0, le=1)
    error: str | None = None
    cached: bool = False
    model_version: str | None = None

    @property
    def row_key(self) -> str:
        return f"{self.graph}:{self.fact_id}"


_BINARY_LINE = re.compile(r"^[01](?:\s*\$\s*[01])*$")


def parse_binary(raw: str, n: int) -> list[int] | str:
    """The last line made only of 0/1 values joined by '$'; its length must be n."""
    lines = [line.strip().strip("`*").strip() for line in _THINK.sub("", raw).splitlines()]
    lines = [line for line in lines if line]
    found = [line for line in lines if _BINARY_LINE.match(line)]
    if not found:
        return "JUDGE_OUTPUT_INVALID"
    scores = [int(x) for x in found[-1].split("$")]
    if len(scores) != n:
        return "JUDGE_SCORE_COUNT_MISMATCH"
    return scores


class MineJudge:
    def __init__(self, endpoint: JudgeEndpoint, client: ChatClient | None, cache: ResponseCache, *,
                 prompt_version: str = "mine-judge-v1", on_reject: Callable[[dict[str, Any]], None] | None = None):
        self.endpoint, self.client, self.cache, self.on_reject = endpoint, client, cache, on_reject
        self.prompt_version = prompt_version
        self.prompt = load_prompt(prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)

    def identity(self) -> dict[str, Any]:
        return {"task": "mine-judge", **self.endpoint.identity(), "prompt_version": self.prompt_version,
                "prompt_hash": self.prompt_hash}

    def messages(self, items: list[tuple[FactItem, list[str]]]) -> list[dict[str, str]]:
        parts = [self.prompt.rstrip()]
        for i, (fact, context) in enumerate(items, start=1):
            parts.append(f"### Item {i}\nContext:\n" + "\n".join(context) + f"\nCorrect answer: {fact.text}")
        return [{"role": "user", "content": "\n\n".join(parts)}]

    def cache_key(self, items: list[tuple[FactItem, list[str]]]) -> str:
        return stable_hash({**self.identity(), "items": [[f.fact_id, f.text, ctx] for f, ctx in items]})

    def is_cached(self, items: list[tuple[FactItem, list[str]]]) -> bool:
        return self.cache.get(self.cache_key(items)) is not None

    def judge(self, graph: str, items: list[tuple[FactItem, list[str]]]) -> list[FactJudgement]:
        def errors(code: str, **extra: Any) -> list[FactJudgement]:
            return [FactJudgement(fact_id=f.fact_id, graph=graph, rater=self.endpoint.name, status="ERROR", error=code,
                                  **extra) for f, _ in items]

        key = self.cache_key(items)
        raw = self.cache.get(key)
        cached, model_version = raw is not None, None
        if raw is None:
            if self.client is None:
                return errors("NO_CLIENT")
            answer = _call(self.endpoint, self.client, self.messages(items))
            if isinstance(answer, str):
                return errors("JUDGE_" + answer)
            raw, model_version = answer
        parsed = parse_binary(raw, len(items))
        if isinstance(parsed, str):
            if self.on_reject is not None and not cached:
                self.on_reject({"step": "judge", "judge": self.endpoint.name, "graph": graph, "error": parsed,
                                "model_version": model_version, "fact_ids": [f.fact_id for f, _ in items], "raw": raw})
            return errors(parsed, cached=cached, model_version=model_version)
        if not cached:
            self.cache.put(key, raw)
        return [FactJudgement(fact_id=f.fact_id, graph=graph, rater=self.endpoint.name, status="OK", score=s,
                              cached=cached, model_version=model_version) for (f, _), s in zip(items, parsed, strict=True)]


def fact_batches(facts: list[FactItem], k: int) -> list[list[FactItem]]:
    """Facts of one document per call, at most k, in document then fact order."""
    by_doc: dict[str, list[FactItem]] = defaultdict(list)
    for f in sorted(facts, key=lambda f: (f.document_version_id, f.no)):
        by_doc[f.document_version_id].append(f)
    return [items[i:i + k] for doc in sorted(by_doc) for items in [by_doc[doc]] for i in range(0, len(items), k)]


def facts_for_gt(facts: list[FactItem], rows: dict[str, FactJudgement]) -> list[FactItem]:
    """The facts this rater scored 0 on G_0 (= its R_new): only they are checked on G_T."""
    out = []
    for f in facts:
        j = rows.get(f"G0:{f.fact_id}")
        if j is not None and j.status == "OK" and j.score == 0:
            out.append(f)
    return out


def load_judgements(path: str | Path) -> dict[str, dict[str, FactJudgement]]:
    path = Path(path)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {rater: {k: FactJudgement.model_validate(j) for k, j in rows.items()} for rater, rows in data["raters"].items()}


def merge_judgements(store: dict[str, dict[str, FactJudgement]], new: Iterable[FactJudgement]) -> None:
    """Latest answer wins, except that an ERROR never replaces an OK score."""
    for j in new:
        rows = store.setdefault(j.rater, {})
        old = rows.get(j.row_key)
        if j.status == "ERROR" and old is not None and old.status == "OK":
            continue
        rows[j.row_key] = j


def save_judgements(path: str | Path, store: dict[str, dict[str, FactJudgement]], *, eval_version: str) -> None:
    save_json(path, {"eval_version": eval_version,
                     "raters": {r: {k: j.model_dump() for k, j in sorted(rows.items())} for r, rows in sorted(store.items())}})


# --------------------------------------------------------------------------- human check of the judge


# MINE: "we validated its reliability by manually scoring 60 randomly selected fact-KG pairs and comparing
# them to LLM judgments, achieving 90.2% agreement and a correlation of 0.80".
HUMAN_SHEET_COLUMNS = ["pair", "graph", "fact_id", "fact", "context", "score", "note"]


def sample_pairs(store: dict[str, dict[str, FactJudgement]], n: int, seed: str) -> list[str]:
    """n row keys ("G0:<fact>" / "GT:<fact>") drawn at random among those every LLM judge scored."""
    llm = [rows for rater, rows in store.items() if rater != HUMAN]
    common = sorted(set.intersection(*[{k for k, j in rows.items() if j.status == "OK"} for rows in llm])) if llm else []
    if len(common) <= n:
        return common
    return sorted(random.Random(stable_hash([seed, "human-pairs"])).sample(common, n))


def export_human_sheet(path: str | Path, pairs: list[str], facts: dict[str, FactItem],
                       contexts: dict[str, dict[str, Any]], *, seed: str) -> None:
    order = list(pairs)
    random.Random(stable_hash([seed, "human-order"])).shuffle(order)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=HUMAN_SHEET_COLUMNS)
        writer.writeheader()
        for i, key in enumerate(order, start=1):
            graph, fid = key.split(":", 1)
            writer.writerow({"pair": i, "graph": graph, "fact_id": fid, "fact": facts[fid].text,
                             "context": "\n".join(contexts[graph][fid]["triples"]), "score": "", "note": ""})


def import_human_sheet(path: str | Path, known_keys: Iterable[str]) -> tuple[list[FactJudgement], int]:
    known, out, blank = set(known_keys), [], 0
    with Path(path).open(encoding="utf-8-sig", newline="") as fh:
        for line_no, row in enumerate(csv.DictReader(fh), start=2):
            key = f"{(row.get('graph') or '').strip()}:{(row.get('fact_id') or '').strip()}"
            if key not in known:
                raise ValueError(f"line {line_no}: unknown pair {key!r}")
            score = (row.get("score") or "").strip()
            if not score:
                blank += 1
                continue
            if score not in ("0", "1"):
                raise ValueError(f"line {line_no}: score must be 0 or 1, got {score!r}")
            graph, fid = key.split(":", 1)
            out.append(FactJudgement(fact_id=fid, graph=graph, rater=HUMAN, status="OK", score=int(score)))
    return out, blank


# --------------------------------------------------------------------------- scoring


def _pct(num: int, den: int) -> float | None:
    return round(100 * num / den, 2) if den else None


def _ok(rows: dict[str, FactJudgement], key: str) -> int | None:
    j = rows.get(key)
    return j.score if j is not None and j.status == "OK" else None


def coverage_of(facts: list[FactItem], rows: dict[str, FactJudgement], contexts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One rater. R_new = facts scored 0 on G_0; coverage = share of R_new scored 1 on G_T. `macro` is MINE's
    aggregation (per-article share, averaged over articles with a non-empty R_new); `micro` pools the facts."""
    by_doc: dict[str, list[FactItem]] = defaultdict(list)
    for f in facts:
        by_doc[f.document_version_id].append(f)
    g0_scored = g0_one = g0_errors = 0
    r_new = recovered = gt_errors = gt_missing = recovered_without_added = 0
    per_doc = {}
    for doc, items in sorted(by_doc.items()):
        d_new = d_rec = 0
        for f in items:
            g0 = _ok(rows, f"G0:{f.fact_id}")
            if g0 is None:
                g0_errors += f"G0:{f.fact_id}" in rows
                continue
            g0_scored += 1
            if g0 == 1:
                g0_one += 1
                continue
            gt = _ok(rows, f"GT:{f.fact_id}")
            if gt is None:
                if f"GT:{f.fact_id}" in rows:
                    gt_errors += 1
                else:
                    gt_missing += 1
                continue
            r_new += 1
            d_new += 1
            if gt == 1:
                recovered += 1
                d_rec += 1
                ctx = contexts.get("GT", {}).get(f.fact_id)
                if ctx is not None and not any(ctx["added"]):
                    recovered_without_added += 1
        per_doc[doc] = {"facts": len(items), "r_new": d_new, "recovered": d_rec, "coverage": _pct(d_rec, d_new)}
    covered_docs = [v["coverage"] for v in per_doc.values() if v["coverage"] is not None]
    return {
        "facts": len(facts),
        "g0_scored": g0_scored,
        "g0_errors": g0_errors,
        "already_represented": g0_one,
        "already_represented_pct": _pct(g0_one, g0_scored),
        "r_new": r_new,
        "gt_errors": gt_errors,
        "gt_missing": gt_missing,
        "recovered": recovered,
        "recovered_without_added_triple_in_context": recovered_without_added,
        "coverage_micro": _pct(recovered, r_new),
        "coverage_macro": round(sum(covered_docs) / len(covered_docs), 2) if covered_docs else None,
        "documents_with_r_new": len(covered_docs),
        "per_document": per_doc,
        "model_versions": sorted({j.model_version for j in rows.values() if j.model_version}),
    }


def _pairs(a: dict[str, FactJudgement], b: dict[str, FactJudgement], keys: Iterable[str]) -> list[tuple[int, int]]:
    out = []
    for k in keys:
        x, y = _ok(a, k), _ok(b, k)
        if x is not None and y is not None:
            out.append((x, y))
    return out


def phi(pairs: list[tuple[int, int]]) -> float | None:
    """Pearson correlation of two 0/1 series (MINE reports the judge-human correlation)."""
    n = len(pairs)
    if not n:
        return None
    mx, my = sum(x for x, _ in pairs) / n, sum(y for _, y in pairs) / n
    cov = sum((x - mx) * (y - my) for x, y in pairs)
    vx, vy = sum((x - mx) ** 2 for x, _ in pairs), sum((y - my) ** 2 for _, y in pairs)
    return round(cov / math.sqrt(vx * vy), 3) if vx and vy else None


def agreement(a: dict[str, FactJudgement], b: dict[str, FactJudgement], keys: Iterable[str]) -> dict[str, Any]:
    pairs = _pairs(a, b, keys)
    kappa = cohen_kappa([bool(x) for x, _ in pairs], [bool(y) for _, y in pairs]) if pairs else None
    return {"n": len(pairs), "agreement": _pct(sum(x == y for x, y in pairs), len(pairs)),
            "kappa": None if kappa is None else round(kappa, 3), "correlation": phi(pairs)}


def score_report(facts: list[FactItem], store: dict[str, dict[str, FactJudgement]],
                 contexts: dict[str, dict[str, Any]], *, excluded: Iterable[str] = ()) -> dict[str, Any]:
    drop = set(excluded)
    kept = [f for f in facts if f.fact_id not in drop]
    llm = {r: rows for r, rows in sorted(store.items()) if r != HUMAN}
    report: dict[str, Any] = {
        "documents": len({f.document_version_id for f in kept}),
        "facts": len(kept),
        "facts_excluded_by_check": len(facts) - len(kept),
        "coverage": {r: coverage_of(kept, rows, contexts) for r, rows in llm.items()},
        "judge_agreement": [],
    }
    for a, b in combinations(sorted(llm), 2):
        g0_keys = [f"G0:{f.fact_id}" for f in kept]
        gt_keys = [f"GT:{f.fact_id}" for f in kept]
        report["judge_agreement"].append({"a": a, "b": b, "G0": agreement(llm[a], llm[b], g0_keys),
                                          "GT": agreement(llm[a], llm[b], gt_keys)})
    if any(k.startswith("M2:") for rows in llm.values() for k in rows):
        report["mine1_module2"] = {r: mine1_report(kept, rows) for r, rows in llm.items()}
        for row, (a, b) in zip(report["judge_agreement"], combinations(sorted(llm), 2)):
            row["M2"] = agreement(llm[a], llm[b], [f"M2:{f.fact_id}" for f in kept])
    if HUMAN in store:
        keys = sorted(store[HUMAN])
        report["vs_human"] = {r: agreement(store[HUMAN], rows, keys) for r, rows in llm.items()}
        report["human_pairs"] = len(keys)
    return report


def render_markdown(report: dict[str, Any], *, title: str = "KG update coverage (MINE protocol)") -> str:
    def fmt(x: Any) -> str:
        return "—" if x is None else (f"{x:.2f}" if isinstance(x, float) else str(x))

    lines = [f"# {title}", "",
             f"{report['documents']} documents, {report['facts']} reference facts "
             f"({report['facts_excluded_by_check']} removed by the manual check). For each judge: facts scored 1 on "
             "G_0 are already represented; the rest (R_new) are checked on G_T; coverage = share of R_new scored 1 "
             "on G_T. Macro = MINE's average of per-document shares.", "",
             "## 1. Coverage per judge", "",
             "| Judge | Scored on G_0 | Already in G_0 | R_new | Recovered on G_T | Coverage % (micro) | Coverage % (macro) | Errors G_0 / G_T | Recovered, no added triple in context |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r, c in report["coverage"].items():
        lines.append(f"| {r} | {c['g0_scored']} | {c['already_represented']} ({fmt(c['already_represented_pct'])}%) | "
                     f"{c['r_new']} | {c['recovered']} | {fmt(c['coverage_micro'])} | {fmt(c['coverage_macro'])} | "
                     f"{c['g0_errors']} / {c['gt_errors']} | {c['recovered_without_added_triple_in_context']} |")
    raters = list(report["coverage"])
    docs = sorted({d for c in report["coverage"].values() for d in c["per_document"]})
    lines += ["", "### Per document (recovered / R_new)", "", "| Document | " + " | ".join(raters) + " |",
              "|---|" + "---:|" * len(raters)]
    for d in docs:
        cells = []
        for r in raters:
            v = report["coverage"][r]["per_document"].get(d)
            cells.append(f"{v['recovered']}/{v['r_new']}" if v else "—")
        lines.append(f"| {d} | " + " | ".join(cells) + " |")
    if "mine1_module2" in report:
        lines += ["", "### MINE-1 on Module 2's output (each document's own triples; KGGen: 66.07%, GraphRAG 47.80%, "
                  "OpenIE 29.84%)", "",
                  "| Judge | Facts scored | MINE-1 % (macro, as MINE) | MINE-1 % (micro) | Errors |", "|---|---:|---:|---:|---:|"]
        for r, m in report["mine1_module2"].items():
            lines.append(f"| {r} | {m['scored']} | {fmt(m['mine1_macro'])} | {fmt(m['mine1_micro'])} | {m['errors']} |")
        lines += ["", "### Where the new facts (R_new) are lost", "",
                  "| Judge | R_new | In Module 2 output → in G_T | In Module 2 output → not in G_T | Not in Module 2 output → in G_T | "
                  "Not in Module 2 output → not in G_T | % of R_new extracted | % of extracted kept in G_T |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for r, m in report["mine1_module2"].items():
            f = m["r_new_funnel"]
            lines.append(f"| {r} | {f['r_new']} | {f['extracted_in_kg']} | {f['extracted_not_in_kg']} | "
                         f"{f['not_extracted_in_kg']} | {f['not_extracted_not_in_kg']} | {fmt(m['r_new_extracted_pct'])} | "
                         f"{fmt(m['extracted_kept_in_kg_pct'])} |")
    lines += ["", "## 2. Agreement between judges", "",
              "| Judge A | Judge B | Graph | n | Agreement % | κ | Correlation |", "|---|---|---|---:|---:|---:|---:|"]
    for row in report["judge_agreement"]:
        for g in [g for g in ("G0", "GT", "M2") if g in row]:
            m = row[g]
            lines.append(f"| {row['a']} | {row['b']} | {g} | {m['n']} | {fmt(m['agreement'])} | {fmt(m['kappa'])} | "
                         f"{fmt(m['correlation'])} |")
    if "vs_human" in report:
        lines += ["", f"## 3. Judges against the human rater ({report['human_pairs']} fact-KG pairs; MINE: 60 pairs, "
                  "90.2% agreement, correlation 0.80)", "",
                  "| Judge | n | Agreement % | κ | Correlation |", "|---|---:|---:|---:|---:|"]
        for r, m in report["vs_human"].items():
            lines.append(f"| {r} | {m['n']} | {fmt(m['agreement'])} | {fmt(m['kappa'])} | {fmt(m['correlation'])} |")
    versions = {r: c["model_versions"] for r, c in report["coverage"].items() if c["model_versions"]}
    if versions:
        lines += ["", "Model versions reported by the endpoints: "
                  + "; ".join(f"{r}: {', '.join(v)}" for r, v in versions.items())]
    return "\n".join(lines) + "\n"
