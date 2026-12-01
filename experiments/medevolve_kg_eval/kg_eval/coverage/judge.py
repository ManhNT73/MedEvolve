"""MINE's judge (does the context entail the fact? 1 / 0) and the human check of the judge (MINE: "we validated
its reliability by manually scoring 60 randomly selected fact-KG pairs and comparing them to LLM judgments,
achieving 90.2% agreement and a correlation of 0.80")."""

from __future__ import annotations

import random
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field

from kg_eval.core.endpoints import HUMAN
from kg_eval.core.model import PromptedModel, strip_think
from kg_eval.core.store import read_sheet, write_sheet
from kg_eval.coverage.facts import FactItem
from medevolve.domain.hashing import stable_hash

GRAPHS = ("G0", "GT")


class FactJudgement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact_id: str
    graph: Literal["G0", "GT", "M2"]  # M2 = the article's own Module 2 output (MINE-1 as published)
    rater: str
    status: Literal["OK", "ERROR"]
    score: int | None = Field(default=None, ge=0, le=1)
    error: str | None = None
    cached: bool = False
    model_version: str | None = None

    @property
    def key(self) -> str:
        return f"{self.graph}:{self.fact_id}"


Rows = dict[str, FactJudgement]  # "<graph>:<fact_id>" -> judgement


def ok_score(rows: Rows, key: str) -> int | None:
    j = rows.get(key)
    return j.score if j is not None and j.status == "OK" else None


_BINARY_LINE = re.compile(r"^[01](?:\s*\$\s*[01])*$")


def parse_binary(raw: str, n: int) -> list[int] | str:
    """The last line made only of 0/1 values joined by '$'; its length must be n."""
    lines = [line.strip().strip("`*").strip() for line in strip_think(raw).splitlines()]
    found = [line for line in lines if line and _BINARY_LINE.match(line)]
    if not found:
        return "JUDGE_OUTPUT_INVALID"
    scores = [int(x) for x in found[-1].split("$")]
    if len(scores) != n:
        return "JUDGE_SCORE_COUNT_MISMATCH"
    return scores


Items = list[tuple[FactItem, list[str]]]  # (fact, its context lines)


class MineJudge(PromptedModel):
    task = "mine-judge"  # cache identity: unchanged since the first runs, so their caches stay valid
    default_prompt = "mine-judge-v1"

    def messages(self, items: Items) -> list[dict[str, str]]:
        parts = [self.prompt.rstrip()]
        for i, (fact, context) in enumerate(items, start=1):
            parts.append(f"### Item {i}\nContext:\n" + "\n".join(context) + f"\nCorrect answer: {fact.text}")
        return [{"role": "user", "content": "\n\n".join(parts)}]

    def cache_key(self, items: Items) -> str:
        return self.key({"items": [[f.fact_id, f.text, ctx] for f, ctx in items]})

    def is_cached(self, items: Items) -> bool:
        return self.has(self.cache_key(items))

    def judge(self, graph: str, items: Items) -> list[FactJudgement]:
        def errors(code: str, **extra: Any) -> list[FactJudgement]:
            return [FactJudgement(fact_id=f.fact_id, graph=graph, rater=self.endpoint.name, status="ERROR", error=code,
                                  **extra) for f, _ in items]

        key = self.cache_key(items)
        answer = self.ask(key, lambda: self.messages(items))
        if isinstance(answer, str):
            return errors(answer if answer == "NO_CLIENT" else "JUDGE_" + answer)
        parsed = parse_binary(answer.text, len(items))
        if isinstance(parsed, str):
            self.reject(answer, parsed, graph=graph, fact_ids=[f.fact_id for f, _ in items])
            return errors(parsed, cached=answer.cached, model_version=answer.model_version)
        self.keep(key, answer)
        return [FactJudgement(fact_id=f.fact_id, graph=graph, rater=self.endpoint.name, status="OK", score=s,
                              cached=answer.cached, model_version=answer.model_version)
                for (f, _), s in zip(items, parsed, strict=True)]


def fact_batches(facts: list[FactItem], k: int) -> list[list[FactItem]]:
    """Facts of one document per call, at most k, in document then fact order."""
    by_doc: dict[str, list[FactItem]] = defaultdict(list)
    for f in sorted(facts, key=lambda f: (f.document_version_id, f.no)):
        by_doc[f.document_version_id].append(f)
    return [items[i:i + k] for doc in sorted(by_doc) for items in [by_doc[doc]] for i in range(0, len(items), k)]


def facts_for_gt(facts: list[FactItem], rows: Rows) -> list[FactItem]:
    """The facts this rater scored 0 on G_0 (= its R_new): only they are checked on G_T."""
    return [f for f in facts if ok_score(rows, f"G0:{f.fact_id}") == 0]


# --------------------------------------------------------------------------- human check of the judge

HUMAN_SHEET_COLUMNS = ["pair", "graph", "fact_id", "fact", "context", "score", "note"]


def sample_pairs(raters: dict[str, Rows], n: int, seed: str) -> list[str]:
    """n row keys ("G0:<fact>" / "GT:<fact>") drawn at random among those every LLM judge scored."""
    llm = [rows for rater, rows in raters.items() if rater != HUMAN]
    common = sorted(set.intersection(*[{k for k, j in rows.items() if j.status == "OK"} for rows in llm])) if llm else []
    if len(common) <= n:
        return common
    return sorted(random.Random(stable_hash([seed, "human-pairs"])).sample(common, n))


def export_human_sheet(path: str | Path, pairs: list[str], facts: dict[str, FactItem],
                       contexts: dict[str, dict[str, Any]], *, seed: str) -> None:
    order = list(pairs)
    random.Random(stable_hash([seed, "human-order"])).shuffle(order)
    rows = []
    for i, key in enumerate(order, start=1):
        graph, fid = key.split(":", 1)
        rows.append({"pair": i, "graph": graph, "fact_id": fid, "fact": facts[fid].text,
                     "context": "\n".join(contexts[graph][fid]["triples"]), "score": "", "note": ""})
    write_sheet(path, HUMAN_SHEET_COLUMNS, rows)


def import_human_sheet(path: str | Path, known_keys: Iterable[str]) -> tuple[list[FactJudgement], int]:
    known, out, blank = set(known_keys), [], 0
    for line_no, row in read_sheet(path):
        key = f"{row.get('graph', '')}:{row.get('fact_id', '')}"
        if key not in known:
            raise ValueError(f"line {line_no}: unknown pair {key!r}")
        score = row.get("score", "")
        if not score:
            blank += 1
            continue
        if score not in ("0", "1"):
            raise ValueError(f"line {line_no}: score must be 0 or 1, got {score!r}")
        graph, fid = key.split(":", 1)
        out.append(FactJudgement(fact_id=fid, graph=graph, rater=HUMAN, status="OK", score=int(score)))
    return out, blank
