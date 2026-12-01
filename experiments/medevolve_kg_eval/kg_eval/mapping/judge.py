"""The link judge: numbered items, partial answers kept, rounds that ask again only the links left without a score."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Callable, Iterable

from kg_eval.core.model import PromptedModel, run_parallel, strip_think
from kg_eval.core.scale import Judgement
from kg_eval.mapping.population import STRATA
from kg_eval.mapping.render import LinkItem

_NUMBERED = re.compile(r"\[\s*(\d+)\s*\]\s*[:=]?\s*([0-3](?:\.0+)?)(?![\d.])")
_SCORE_LINE = re.compile(r"^(?:\[\s*\d+\s*\]\s*[:=]?\s*[0-3](?:\.0+)?\s*(?:\$\s*)?)+$")
_PLAIN_LINE = re.compile(r"^[0-3](?:\.0+)?(?:\s*\$\s*[0-3](?:\.0+)?)*$")


def item_block(n: int, item: LinkItem) -> str:
    return f"[{n}]\nHead: {item.head}\nExcerpt: {item.excerpt}\nLink: {item.link}\nTarget: {item.target}"


def parse_numbered(raw: str, n: int) -> tuple[dict[int, int], dict[int, str]] | str:
    """({item number: score}, {item number: analysis}) or an error code. The score line is the last line made only
    of '[k] s' pairs; a number given twice with different scores drops that number. An unnumbered line of exactly
    n scores (MedKGent's own format) is accepted too. Numbers outside 1..n are ignored."""
    lines = [ln.strip().strip("`").strip() for ln in strip_think(raw).splitlines()]
    lines = [ln.removeprefix("Scores:").removeprefix("scores:").strip() for ln in lines if ln]
    scores: dict[int, int] = {}
    numbered = [ln for ln in lines if _SCORE_LINE.match(ln)]
    if numbered:
        seen: dict[int, set[int]] = defaultdict(set)
        for k, s in _NUMBERED.findall(numbered[-1]):
            seen[int(k)].add(int(float(s)))
        scores = {k: next(iter(v)) for k, v in seen.items() if len(v) == 1 and 1 <= k <= n}
    else:
        plain = [ln for ln in lines if _PLAIN_LINE.match(ln)]
        if not plain:
            return "JUDGE_OUTPUT_INVALID"
        values = [int(float(x)) for x in plain[-1].split("$")]
        if len(values) != n:
            return "JUDGE_SCORE_COUNT_MISMATCH"
        scores = {i + 1: v for i, v in enumerate(values)}
    if not scores:
        return "JUDGE_OUTPUT_INVALID"
    analysis = next((ln for ln in lines if ln.lower().startswith("analysis:")), "")
    body = analysis[len("analysis:"):].strip()
    # an item's analysis runs to the next "[k]", whatever separates them ("; [2]" as asked, or ". [2]")
    parts = {int(m.group(1)): m.group(2).strip().rstrip(";").strip()
             for m in re.finditer(r"\[\s*(\d+)\s*\]\s*(.*?)(?=\s*;?\s*\[\s*\d+\s*\]|$)", body)}
    return scores, {k: parts.get(k, body) for k in scores}


class LinkJudge(PromptedModel):
    task = "link-quality"  # cache identity: unchanged since the first runs, so their caches stay valid
    default_prompt = "link-quality-v1"

    def messages(self, batch: list[LinkItem]) -> list[dict[str, str]]:
        body = "\n\n".join(item_block(i, it) for i, it in enumerate(batch, start=1))
        return [{"role": "user", "content": self.prompt.rstrip() + "\n\n### Items\n" + body}]

    def cache_key(self, batch: list[LinkItem]) -> str:
        return self.key({"items": [[it.link_id, item_block(0, it)] for it in batch]})

    def is_cached(self, batch: list[LinkItem]) -> bool:
        return self.has(self.cache_key(batch))

    def _error(self, item: LinkItem, code: str, **extra) -> Judgement:
        return Judgement(item_id=item.link_id, rater=self.endpoint.name, status="ERROR", error=code, **extra)

    def judge_batch(self, batch: list[LinkItem]) -> list[Judgement]:
        key = self.cache_key(batch)
        answer = self.ask(key, lambda: self.messages(batch))
        if isinstance(answer, str):
            code = answer if answer == "NO_CLIENT" else "JUDGE_" + answer
            return [self._error(it, code) for it in batch]
        parsed = parse_numbered(answer.text, len(batch))
        missing = [] if isinstance(parsed, str) else [i for i in range(1, len(batch) + 1) if i not in parsed[0]]
        if isinstance(parsed, str) or missing:
            self.reject(answer, parsed if isinstance(parsed, str) else "JUDGE_SCORE_MISSING", missing=missing,
                        link_ids=[it.link_id for it in batch])
        meta = {"cached": answer.cached, "model_version": answer.model_version}
        if isinstance(parsed, str):
            return [self._error(it, parsed, **meta) for it in batch]
        self.keep(key, answer)  # an answer with at least one score is kept; its missing items go to a new batch
        scores, analyses = parsed
        return [Judgement(item_id=it.link_id, rater=self.endpoint.name, status="OK", score=scores[i],
                          rationale=analyses[i], **meta) if i in scores else self._error(it, "JUDGE_SCORE_MISSING", **meta)
                for i, it in enumerate(batch, start=1)]


def link_batches(items: list[LinkItem], k: int) -> list[list[LinkItem]]:
    """Calls of at most k links in stratum order (sample order within a stratum); a call may span two strata, so
    the number of calls is ⌈n / k⌉."""
    order = [it for s in STRATA for it in items if it.stratum == s]
    return [order[i:i + k] for i in range(0, len(order), k)]


def retry_batches(todo: list[LinkItem], k: int, rnd: int) -> list[list[LinkItem]]:
    """Round `rnd` ≥ 1: the links still without a score, in a different order each round (reversed, then
    interleaved), so a batch is not the same prompt as the one that failed."""
    order = list(reversed(todo)) if rnd % 2 else todo[::2] + todo[1::2]
    return [order[i:i + k] for i in range(0, len(order), k)]


def run_rounds(judge: LinkJudge, items: list[LinkItem], k: int, rounds: Iterable[int], *,
               done: Callable[[str], bool], on_batch: Callable[[list[Judgement]], None], workers: int = 1,
               log: Callable[[str], None] = print, key: Callable[[Any], str] = lambda it: it.link_id,
               first_batches: Callable[[list, int], list[list]] | None = None) -> bool:
    """Round 0 asks every link not yet scored (`done`), in stratum order; each round ≥ 1 regroups the links still
    without a score (`retry_batches`: new prompts, so neither a cached partial answer nor the prompt that failed is
    repeated). Each round starts with one batch alone: if the judge is unreachable it is skipped instead of
    spending a request per batch, and the result is False (True otherwise). FatalJudgeError (cap) and
    JudgeRefused (auth, billing, quota) propagate. Other item types pass their `key` and round-0 batching
    (`first_batches`, default `link_batches`); `judge` only needs `endpoint` and `judge_batch`."""
    first_batches = first_batches or link_batches
    for rnd in rounds:
        todo = [it for it in items if not done(key(it))]
        if not todo:
            return True
        batches = first_batches(todo, k) if rnd == 0 else retry_batches(todo, k, rnd)
        log(f"  {judge.endpoint.name} round {rnd}: {len(todo)} items, {len(batches)} calls")
        first = judge.judge_batch(batches[0])
        on_batch(first)
        if all(j.status == "ERROR" and (j.error or "").startswith("JUDGE_UNAVAILABLE") for j in first):
            log(f"  {judge.endpoint.name}: unavailable ({first[0].error}), skipped")
            return False
        run_parallel(judge.judge_batch, batches[1:], workers=workers, on_result=on_batch)
    return True
