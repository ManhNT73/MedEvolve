"""Triple quality assessment following MedKGent (Zhang et al., npj Digit. Med. 2026; arXiv 2508.12393 v3,
"Quality assessment"). Protocol: docs/triple-quality-evaluation.md.

MedKGent's protocol, kept as is:
- It scores the triples the extraction agent produced from randomly sampled documents, keeping every
  triple of each sampled document.
- Each judge sees the document together with its triples in one prompt. The prompt is MedKGent's own,
  verbatim (Supplementary Fig. 7a of arXiv v3, p. 26; Extended Data Fig. 3a of v2): `### Abstract` and
  `### Triples` sections, triples written as "Head | Relation | Tail" joined by ' $ ', and an answer of two
  lines, 'Analysis: …' then the scores joined by ' $ '. The only line added is one that tells the model to
  treat the abstract and triples as data (CLAUDE.md prompt-injection rule).
- The scale has four levels: Correct 3, Likely Correct 2, Likely Incorrect 1, Incorrect 0. A triple is
  valid when its score is at least 2.
- The judges are LLMs that are not the extraction model, plus human raters.
- Reported: validity overall and per relation type for each judge; precision, recall and F1 of each LLM
  with the human labels as reference (positive class = valid); pairwise Cohen's kappa on validity.

Changes needed for MedEvolve:
- A triple is a Module 2 claim (subject mention, predicate, object mention). A NEGATIVE claim is shown
  as NOT_<predicate>.
- Documents are articles, longer than abstracts. When a document has more than `max_triples_per_call`
  triples, they are split over several calls, and each call carries the full document.
- Entities have no aliases (Module 2 mentions are surfaces), so a triple is "subject | relation | object".
- A judge answer that is malformed or incomplete is recorded as ERROR. ERROR is never counted as valid,
  and it is reported apart from the scores.
- The shared client in `medevolve.llm` always asks for a JSON object. MedKGent's answer is plain text, so
  this module uses `TextChatClient`, which sends the same request without `response_format`.
"""

from __future__ import annotations

import csv
import json
import random
import re
from collections import Counter, defaultdict
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Iterable, Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.domain.schemas import ExtractionResult
from medevolve.evaluation.relation_review import cohen_kappa
from medevolve.llm import (
    ChatClient,
    ChatCompletion,
    OpenRouterChatClient,
    RequestCapExceeded,
    ResponseCache,
    _completion_json,
    chat_client_for,
)

PROMPT_DIR = Path(__file__).parent / "prompts"
RUBRIC = {3: "Correct", 2: "Likely Correct", 1: "Likely Incorrect", 0: "Incorrect"}
VALID_THRESHOLD = 2
HUMAN = "human"
# Provider answers that mean "stop the run" (auth, billing, quota), not "this batch failed".
STOP_HTTP_STATUSES = {401, 402, 403, 429}


# --------------------------------------------------------------------------- triples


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


# --------------------------------------------------------------------------- config


class JudgeEndpoint(BaseModel):
    """One LLM judge: an OpenAI-compatible endpoint (fields read by `medevolve.llm.chat_client_for`)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    model: str = Field(min_length=1)
    provider: str | None = None
    base_url: str | None = None
    base_url_env: str | None = None
    api_key_env: str = Field(min_length=1)
    reasoning_effort: str | None = None
    enable_thinking: bool | None = None
    temperature: float = 0.0
    max_output_tokens: int = Field(default=8192, ge=256)
    request_timeout_seconds: float = Field(default=180, gt=0)

    def identity(self) -> dict[str, Any]:
        """What changes an answer: part of every cache key (the key value itself never is).
        `max_output_tokens` is not: it only decides whether an answer is cut off, and a cut-off answer is
        malformed and never cached, so raising it re-asks only the calls that were cut off."""
        return {
            "model": self.model, "provider": self.provider, "base_url": self.base_url,
            "base_url_env": self.base_url_env, "reasoning_effort": self.reasoning_effort,
            "enable_thinking": self.enable_thinking, "temperature": self.temperature,
        }


class TripleEvalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eval_version: str = Field(min_length=1)
    prompt_version: str = "triple-quality-v1"
    languages: list[str] = Field(default_factory=lambda: ["vi"], min_length=1)
    seed: str = Field(min_length=1)
    llm_documents: int | None = Field(default=None, ge=1)  # None = every in-scope document with triples
    human_documents: int | None = Field(default=None, ge=1)  # None = every LLM-judged document
    max_triples_per_call: int = Field(default=20, ge=1)
    judges: list[JudgeEndpoint] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_judges(self):
        names = [j.name for j in self.judges]
        if len(set(names)) != len(names):
            raise ValueError("judge names must be unique")
        if HUMAN in names:
            raise ValueError(f"judge name {HUMAN!r} is reserved for the human rater")
        return self


def load_config(path: str | Path) -> TripleEvalConfig:
    return TripleEvalConfig.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def model_family(model: str) -> str:
    """Leading letters of the model id: deepseek-v4.1-flash -> deepseek, qwen3.8-flash -> qwen, glm-5.3 -> glm."""
    match = re.match(r"[a-z]+", model.lower())
    return match.group(0) if match else model.lower()


def check_judges_independent(config: TripleEvalConfig, extractor_model_ids: Iterable[str]) -> None:
    """MedKGent's judges are not the extraction model. Refuse a judge of the extractor's model family.
    A router alias (a name that is not a model id) cannot be checked here: the report keeps the
    model_version it returns."""
    families = {model_family(m): m for m in extractor_model_ids}
    for judge in config.judges:
        if model_family(judge.model) in families:
            raise ValueError(f"judge {judge.name!r} ({judge.model}) is of the extraction model's family "
                             f"({families[model_family(judge.model)]})")


def load_prompt(prompt_version: str) -> str:
    path = PROMPT_DIR / f"{prompt_version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown prompt_version {prompt_version!r}")
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- judging


class TripleJudgement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    triple_id: str
    rater: str
    status: Literal["OK", "ERROR"]
    score: int | None = Field(default=None, ge=0, le=3)
    error: str | None = None
    rationale: str = ""
    cached: bool = False
    model_version: str | None = None

    @property
    def valid(self) -> bool | None:
        return None if self.score is None else self.score >= VALID_THRESHOLD


class FatalJudgeError(RuntimeError):
    """Stop judging: request cap reached, or the provider refused (auth, billing, quota)."""


class TextChatClient(OpenRouterChatClient):
    """`OpenRouterChatClient` without `response_format`: MedKGent's answer is two lines of text, not JSON."""

    def complete(
        self, *, model: str, messages: list[dict[str, str]], temperature: float, max_tokens: int
    ) -> ChatCompletion:
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature,
                                "max_tokens": max_tokens, "stream": False}
        if self.provider:
            body["provider"] = {"order": [self.provider], "allow_fallbacks": False, "require_parameters": True}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        if self.enable_thinking is not None:
            body["enable_thinking"] = self.enable_thinking
        response = self.client.post("/chat/completions", json=body, headers={"Authorization": "Bearer " + self.api_key})
        response.raise_for_status()
        data = _completion_json(response)
        usage = {k: int(v) for k, v in (data.get("usage") or {}).items() if isinstance(v, int)}
        return ChatCompletion(text=data["choices"][0]["message"]["content"] or "", model_version=data.get("model"),
                              usage=usage)


def text_client_for(endpoint: JudgeEndpoint) -> TextChatClient:
    """Like `chat_client_for` (key from `api_key_env`, URL from `base_url` / `base_url_env`, same options),
    but the client sends no `response_format`."""
    base = chat_client_for(endpoint)
    client = TextChatClient.__new__(TextChatClient)
    client.__dict__.update(base.__dict__)
    return client


SEPARATOR = " $ "
_SCORE_LINE = re.compile(r"^[0-3](?:\.0+)?(?:\s*\$\s*[0-3](?:\.0+)?)*$")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _clean(surface: str) -> str:
    """A term as written in the prompt. The separators of the triple format are replaced by their
    full-width forms, so that a surface cannot split a triple."""
    return " ".join(surface.replace("$", "＄").replace("|", "｜").split())


def triple_line(t: TripleItem) -> str:
    """MedKGent's format "Head Entity Name (Alias1, Alias2) | Relationship Name | Tail Entity Name (...)".
    Module 2 mentions carry no aliases, so there is no "(...)" part."""
    return f"{_clean(t.subject)} | {t.relation} | {_clean(t.object)}"


def parse_answer(raw: str, n: int) -> tuple[list[int], list[str]] | str:
    """(scores, analyses) from MedKGent's two-line answer, or an error code.

    The scores are the last line made only of 0.0–3.0 values joined by '$'. Their count must equal the
    number of triples. The analyses come from the 'Analysis:' line split on '; '. When that split does not
    give one part per triple, every triple keeps the whole analysis line."""
    text = _THINK.sub("", raw)
    lines = [line.strip().strip("`").strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    score_lines = [line for line in lines if _SCORE_LINE.match(line)]
    if score_lines:
        scores = [int(float(x)) for x in score_lines[-1].split("$")]
    else:
        # the scores appended to the last line instead of on a line of their own: "... text. $ 3.0 $ 2.0"
        tail = []
        parts = lines[-1].split("$") if lines else []
        if not parts or not re.search(r"[^\W\d_]", parts[0]):  # the line must start with text: "7.0 $ 1.0" is invalid
            parts = []
        for part in reversed(parts[1:]):
            if not _SCORE_LINE.match(part.strip()):
                break
            tail.insert(0, int(float(part.strip())))
        if not tail:
            return "JUDGE_OUTPUT_INVALID"
        scores = tail
    if len(scores) != n:
        return "JUDGE_SCORE_COUNT_MISMATCH"
    analysis = next((line for line in lines if line.lower().startswith("analysis:")), "")
    body = analysis[len("analysis:"):].strip()
    parts = [part.strip() for part in body.split("; ")] if body else []
    return scores, parts if len(parts) == n else [body] * n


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


class TripleJudge:
    def __init__(self, endpoint: JudgeEndpoint, client: ChatClient | None, cache: ResponseCache,
                 prompt_version: str = "triple-quality-v1", on_reject: Callable[[dict[str, Any]], None] | None = None):
        self.endpoint, self.client, self.cache = endpoint, client, cache
        self.on_reject = on_reject  # receives each malformed answer (they are not cached, so kept here)
        self.prompt_version = prompt_version
        self.prompt = load_prompt(prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)

    def identity(self) -> dict[str, Any]:
        return {"task": "triple-quality", **self.endpoint.identity(),
                "prompt_version": self.prompt_version, "prompt_hash": self.prompt_hash}

    def messages(self, document_text: str, batch: list[TripleItem]) -> list[dict[str, str]]:
        """One user message: MedKGent's prompt, then the `### Abstract` and `### Triples` sections."""
        content = (self.prompt.rstrip() + "\n\n### Abstract\n" + document_text.strip()
                   + "\n\n### Triples\n" + SEPARATOR.join(triple_line(t) for t in batch))
        return [{"role": "user", "content": content}]

    def cache_key(self, document_text: str, batch: list[TripleItem]) -> str:
        return stable_hash({**self.identity(), "document_sha256": sha256_hex(document_text),
                            "triples": [[t.triple_id, triple_line(t)] for t in batch]})

    def is_cached(self, document_text: str, batch: list[TripleItem]) -> bool:
        return self.cache.get(self.cache_key(document_text, batch)) is not None

    def _errors(self, batch: list[TripleItem], code: str, **extra: Any) -> list[TripleJudgement]:
        return [TripleJudgement(triple_id=t.triple_id, rater=self.endpoint.name, status="ERROR", error=code, **extra)
                for t in batch]

    def judge_batch(self, document_text: str, batch: list[TripleItem]) -> list[TripleJudgement]:
        key = self.cache_key(document_text, batch)
        raw = self.cache.get(key)
        cached = raw is not None
        model_version: str | None = None
        if raw is None:
            if self.client is None:
                return self._errors(batch, "NO_CLIENT")
            try:
                completion = self.client.complete(model=self.endpoint.model, messages=self.messages(document_text, batch),
                                                  temperature=self.endpoint.temperature,
                                                  max_tokens=self.endpoint.max_output_tokens)
            except RequestCapExceeded as exc:
                raise FatalJudgeError(str(exc)) from exc
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in STOP_HTTP_STATUSES:
                    raise FatalJudgeError(f"{self.endpoint.name}: HTTP {exc.response.status_code}") from exc
                return self._errors(batch, f"JUDGE_UNAVAILABLE:HTTP_{exc.response.status_code}")
            except Exception as exc:  # timeout, connection error, malformed body
                return self._errors(batch, f"JUDGE_UNAVAILABLE:{type(exc).__name__}")
            raw, model_version = completion.text, completion.model_version

        parsed = parse_answer(raw, len(batch))
        if isinstance(parsed, str):
            if self.on_reject is not None and not cached:
                self.on_reject({"judge": self.endpoint.name, "error": parsed, "model_version": model_version,
                                "document_version_id": batch[0].document_version_id,
                                "triple_ids": [t.triple_id for t in batch], "raw": raw})
            return self._errors(batch, parsed, cached=cached, model_version=model_version)
        if not cached:  # only well-formed answers are cached, so a malformed one is asked again next time
            self.cache.put(key, raw)
        scores, analyses = parsed
        return [TripleJudgement(triple_id=t.triple_id, rater=self.endpoint.name, status="OK", score=score,
                                rationale=analysis, cached=cached, model_version=model_version)
                for t, score, analysis in zip(batch, scores, analyses, strict=True)]


def plan_requests(judge: TripleJudge, triples: list[TripleItem], texts: dict[str, str], k: int) -> dict[str, int]:
    """Calls needed for these triples: total and not yet cached (= requests a run would send)."""
    all_batches = batches(triples, k)
    cached = sum(judge.is_cached(texts[b[0].document_version_id], b) for b in all_batches)
    return {"documents": len({t.document_version_id for t in triples}), "triples": len(triples),
            "calls": len(all_batches), "cached": cached, "requests": len(all_batches) - cached}


def judge_triples(judge: TripleJudge, triples: list[TripleItem], texts: dict[str, str], k: int,
                  *, on_batch: Any = None, workers: int = 1) -> list[TripleJudgement]:
    """Judge every batch; the result keeps batch order. With workers > 1 the calls run in parallel threads
    (cache and ledger are thread-safe); `on_batch(results)` is always called from this thread, after each
    call, so the caller can save progress. FatalJudgeError propagates once the calls in flight are done;
    calls not yet started are cancelled."""
    missing = sorted({t.document_version_id for t in triples} - set(texts))
    if missing:
        raise ValueError(f"no document text for {missing}")
    all_batches = batches(triples, k)
    done: dict[int, list[TripleJudgement]] = {}

    def finish(i: int, results: list[TripleJudgement]) -> None:
        done[i] = results
        if on_batch is not None:
            on_batch(results)

    if workers <= 1:
        for i, batch in enumerate(all_batches):
            finish(i, judge.judge_batch(texts[batch[0].document_version_id], batch))
    else:
        fatal: FatalJudgeError | None = None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(judge.judge_batch, texts[b[0].document_version_id], b): i
                       for i, b in enumerate(all_batches)}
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
    return [r for i in sorted(done) for r in done[i]]


# --------------------------------------------------------------------------- judgement store


def load_judgements(path: str | Path) -> dict[str, dict[str, TripleJudgement]]:
    path = Path(path)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {rater: {tid: TripleJudgement.model_validate(j) for tid, j in rows.items()}
            for rater, rows in data["raters"].items()}


def merge_judgements(store: dict[str, dict[str, TripleJudgement]], new: Iterable[TripleJudgement]) -> None:
    """Latest answer wins, except that an ERROR never replaces an OK score."""
    for j in new:
        rows = store.setdefault(j.rater, {})
        old = rows.get(j.triple_id)
        if j.status == "ERROR" and old is not None and old.status == "OK":
            continue
        rows[j.triple_id] = j


def save_judgements(path: str | Path, store: dict[str, dict[str, TripleJudgement]], *, eval_version: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"eval_version": eval_version,
            "raters": {r: {tid: j.model_dump() for tid, j in sorted(rows.items())} for r, rows in sorted(store.items())}}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- human sheet

SHEET_COLUMNS = ["doc", "no", "triple_id", "subject", "relation", "object", "score", "note"]


def export_human_sheet(directory: str | Path, triples: list[TripleItem], texts: dict[str, str],
                       documents: list[str], *, seed: str) -> dict[str, Any]:
    """`<dir>/documents/Dnn.txt` (full text) + `<dir>/sheet.csv` (UTF-8 with BOM for Excel; empty `score`
    column) + `<dir>/manifest.json`. Documents come in a seeded random order, triples in extraction order.
    The sheet shows no LLM score."""
    directory = Path(directory)
    order = sorted(documents)
    random.Random(stable_hash([seed, "human-order"])).shuffle(order)
    (directory / "documents").mkdir(parents=True, exist_ok=True)
    doc_labels = {doc: f"D{i:02d}" for i, doc in enumerate(order, start=1)}
    by_doc: dict[str, list[TripleItem]] = defaultdict(list)
    for t in triples:
        if t.document_version_id in doc_labels:
            by_doc[t.document_version_id].append(t)
    rows = []
    for doc in order:
        label = doc_labels[doc]
        (directory / "documents" / f"{label}.txt").write_text(texts[doc], encoding="utf-8")
        for no, t in enumerate(by_doc[doc], start=1):
            rows.append({"doc": label, "no": no, "triple_id": t.triple_id, "subject": t.subject,
                         "relation": t.relation, "object": t.object, "score": "", "note": ""})
    with (directory / "sheet.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SHEET_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    manifest = {"documents": {label: doc for doc, label in doc_labels.items()}, "triples": len(rows),
                "rubric": {str(k): v for k, v in RUBRIC.items()}, "valid_threshold": VALID_THRESHOLD}
    (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def _parse_score(value: str) -> int | None:
    value = value.strip().replace(",", ".")
    if not value:
        return None
    number = float(value)
    if number not in (0, 1, 2, 3):
        raise ValueError(f"score must be 0, 1, 2 or 3, got {value!r}")
    return int(number)


def import_human_sheet(path: str | Path, known_ids: Iterable[str]) -> tuple[list[TripleJudgement], int]:
    """(scored rows as `human` judgements, number of rows left blank). Unknown ids or bad scores raise."""
    known = set(known_ids)
    out, blank = [], 0
    with Path(path).open(encoding="utf-8-sig", newline="") as fh:
        for line_no, row in enumerate(csv.DictReader(fh), start=2):
            tid = (row.get("triple_id") or "").strip()
            if tid not in known:
                raise ValueError(f"line {line_no}: unknown triple_id {tid!r}")
            try:
                score = _parse_score(row.get("score") or "")
            except ValueError as exc:
                raise ValueError(f"line {line_no}: {exc}") from exc
            if score is None:
                blank += 1
                continue
            out.append(TripleJudgement(triple_id=tid, rater=HUMAN, status="OK", score=score,
                                       rationale=(row.get("note") or "").strip()))
    return out, blank


# --------------------------------------------------------------------------- scoring


def _pct(num: int, den: int) -> float | None:
    return round(100 * num / den, 2) if den else None


def validity(triples: list[TripleItem], rows: dict[str, TripleJudgement]) -> dict[str, Any]:
    """One rater: validity (% of scored triples with score >= 2) overall and per relation, score counts."""
    scored = [(t, rows[t.triple_id]) for t in triples if t.triple_id in rows and rows[t.triple_id].status == "OK"]
    errors = sum(1 for t in triples if t.triple_id in rows and rows[t.triple_id].status == "ERROR")
    by_relation: dict[str, list[bool]] = defaultdict(list)
    for t, j in scored:
        by_relation[t.relation].append(bool(j.valid))
    counts = Counter(j.score for _, j in scored)
    return {
        "triples": len(triples),
        "scored": len(scored),
        "errors": errors,
        "missing": len(triples) - len(scored) - errors,
        "validity": _pct(sum(bool(j.valid) for _, j in scored), len(scored)),
        "mean_score": round(sum(int(j.score or 0) for _, j in scored) / len(scored), 3) if scored else None,
        "scores": {RUBRIC[s]: counts.get(s, 0) for s in (3, 2, 1, 0)},
        "by_relation": {rel: {"n": len(v), "validity": _pct(sum(v), len(v))} for rel, v in sorted(by_relation.items())},
        "model_versions": sorted({j.model_version for _, j in scored if j.model_version}),
    }


def _paired(a: dict[str, TripleJudgement], b: dict[str, TripleJudgement], ids: list[str]) -> list[tuple[bool, bool]]:
    return [(bool(a[i].valid), bool(b[i].valid)) for i in ids
            if i in a and i in b and a[i].status == "OK" and b[i].status == "OK"]


def against_reference(reference: dict[str, TripleJudgement], rater: dict[str, TripleJudgement],
                      ids: list[str]) -> dict[str, Any]:
    """Precision / recall / F1 of `rater` with `reference` as the truth; positive class = valid."""
    pairs = _paired(reference, rater, ids)
    tp = sum(1 for ref, pred in pairs if ref and pred)
    fp = sum(1 for ref, pred in pairs if not ref and pred)
    fn = sum(1 for ref, pred in pairs if ref and not pred)
    tn = sum(1 for ref, pred in pairs if not ref and not pred)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    if precision is None or recall is None:
        f1 = None
    else:
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    def pct(x: float | None) -> float | None:
        return None if x is None else round(100 * x, 2)

    return {"n": len(pairs), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": pct(precision), "recall": pct(recall), "f1": pct(f1),
            "accuracy": _pct(tp + tn, len(pairs))}


def pairwise_kappa(raters: dict[str, dict[str, TripleJudgement]], ids: list[str]) -> list[dict[str, Any]]:
    """Cohen's kappa on validity for every pair of raters, over the triples both scored."""
    out = []
    for a, b in combinations(sorted(raters), 2):
        pairs = _paired(raters[a], raters[b], ids)
        out.append({"a": a, "b": b, "n": len(pairs),
                    "kappa": cohen_kappa([x for x, _ in pairs], [y for _, y in pairs]) if pairs else None})
    return out


def score_report(triples: list[TripleItem], raters: dict[str, dict[str, TripleJudgement]],
                 *, human_documents: list[str] | None = None) -> dict[str, Any]:
    """MedKGent's three results: (1) validity per rater, overall and per relation; (2) each LLM against
    the human labels; (3) pairwise Cohen's kappa. (2) and (3) use only the triples of the human subset when
    there is a human rater, so every rater is compared on the same triples."""
    ids = [t.triple_id for t in triples]
    report: dict[str, Any] = {
        "valid_threshold": VALID_THRESHOLD,
        "rubric": {str(k): v for k, v in RUBRIC.items()},
        "documents": len({t.document_version_id for t in triples}),
        "triples": len(triples),
        "relations": dict(sorted(Counter(t.relation for t in triples).items())),
        "validity": {},
    }
    human_triples = triples_of(triples, human_documents) if human_documents is not None else triples
    for rater, rows in sorted(raters.items()):
        scope = human_triples if rater == HUMAN else triples
        report["validity"][rater] = validity(scope, rows)
    if HUMAN in raters:
        hid = [t.triple_id for t in human_triples]
        report["human_subset"] = {"documents": len({t.document_version_id for t in human_triples}), "triples": len(hid)}
        report["vs_human"] = {r: against_reference(raters[HUMAN], rows, hid) for r, rows in sorted(raters.items())
                              if r != HUMAN}
        report["llm_validity_on_human_subset"] = {r: validity(human_triples, rows)["validity"]
                                                  for r, rows in sorted(raters.items()) if r != HUMAN}
        report["pairwise_kappa"] = pairwise_kappa(raters, hid)
    else:
        report["pairwise_kappa"] = pairwise_kappa(raters, ids)
    return report


def render_markdown(report: dict[str, Any], *, title: str = "Triple quality (MedKGent protocol)") -> str:
    def fmt(x: Any) -> str:
        return "—" if x is None else (f"{x:.2f}" if isinstance(x, float) else str(x))

    lines = [f"# {title}", "",
             f"{report['documents']} documents, {report['triples']} triples. A triple is valid when its score is "
             f"≥ {report['valid_threshold']} (3 Correct, 2 Likely Correct, 1 Likely Incorrect, 0 Incorrect).", "",
             "## 1. Validity per rater", "",
             "| Rater | Scored | Errors | Missing | Validity % | Mean score | Correct | Likely C. | Likely I. | Incorrect |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for rater, v in report["validity"].items():
        s = v["scores"]
        lines.append(f"| {rater} | {v['scored']} | {v['errors']} | {v['missing']} | {fmt(v['validity'])} | "
                     f"{fmt(v['mean_score'])} | {s['Correct']} | {s['Likely Correct']} | {s['Likely Incorrect']} | "
                     f"{s['Incorrect']} |")
    relations = sorted({rel for v in report["validity"].values() for rel in v["by_relation"]})
    raters = list(report["validity"])
    lines += ["", "### Validity % per relation", "", "| Relation | " + " | ".join(raters) + " |",
              "|---|" + "---:|" * len(raters)]
    for rel in relations:
        cells = []
        for r in raters:
            row = report["validity"][r]["by_relation"].get(rel)
            cells.append(f"{fmt(row['validity'])} (n={row['n']})" if row else "—")
        lines.append(f"| {rel} | " + " | ".join(cells) + " |")
    if "vs_human" in report:
        hs = report["human_subset"]
        lines += ["", f"## 2. LLM judges against the human rater ({hs['documents']} documents, {hs['triples']} triples)",
                  "", "Positive class = valid.", "",
                  "| Judge | n | Precision | Recall | F1 | Accuracy | Validity % (same triples) |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for r, m in report["vs_human"].items():
            lines.append(f"| {r} | {m['n']} | {fmt(m['precision'])} | {fmt(m['recall'])} | {fmt(m['f1'])} | "
                         f"{fmt(m['accuracy'])} | {fmt(report['llm_validity_on_human_subset'][r])} |")
    lines += ["", "## 3. Pairwise Cohen's kappa (validity)", "", "| Rater A | Rater B | n | κ |", "|---|---|---:|---:|"]
    for row in report["pairwise_kappa"]:
        lines.append(f"| {row['a']} | {row['b']} | {row['n']} | {fmt(row['kappa'])} |")
    versions = {r: v["model_versions"] for r, v in report["validity"].items() if v["model_versions"]}
    if versions:
        lines += ["", "Model versions reported by the endpoints: "
                  + "; ".join(f"{r}: {', '.join(v)}" for r, v in versions.items())]
    return "\n".join(lines) + "\n"
