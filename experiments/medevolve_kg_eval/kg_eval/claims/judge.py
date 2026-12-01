"""MedKGent's judge: prompt, answer parsing, and the judging loop over the batches."""

from __future__ import annotations

import re
from typing import Any

from kg_eval.claims.triples import TripleItem, batches
from kg_eval.core.model import Answer, PromptedModel, run_parallel, strip_think
from kg_eval.core.scale import Judgement
from medevolve.domain.hashing import sha256_hex

SEPARATOR = " $ "
_SCORE_LINE = re.compile(r"^[0-3](?:\.0+)?(?:\s*\$\s*[0-3](?:\.0+)?)*$")


def _clean(surface: str) -> str:
    """A term as written in the prompt. The separators of the triple format are replaced by their full-width
    forms, so that a surface cannot split a triple."""
    return " ".join(surface.replace("$", "＄").replace("|", "｜").split())


def triple_line(t: TripleItem) -> str:
    """MedKGent's "Head Entity Name (Alias1, Alias2) | Relationship Name | Tail Entity Name (...)". Module 2
    mentions carry no aliases, so there is no "(...)" part."""
    return f"{_clean(t.subject)} | {t.relation} | {_clean(t.object)}"


def parse_answer(raw: str, n: int) -> tuple[list[int], list[str]] | str:
    """(scores, analyses) from MedKGent's two-line answer, or an error code.

    The scores are the last line made only of 0.0–3.0 values joined by '$'; their count must equal the number
    of triples. The analyses come from the 'Analysis:' line split on '; '. When that split does not give one
    part per triple, every triple keeps the whole analysis line."""
    lines = [line.strip().strip("`").strip() for line in strip_think(raw).splitlines()]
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


class ClaimJudge(PromptedModel):
    task = "triple-quality"  # cache identity: unchanged since the first runs, so their caches stay valid
    default_prompt = "triple-quality-v1"

    def messages(self, document_text: str, batch: list[TripleItem]) -> list[dict[str, str]]:
        """One user message: MedKGent's prompt, then the `### Abstract` and `### Triples` sections."""
        content = (self.prompt.rstrip() + "\n\n### Abstract\n" + document_text.strip()
                   + "\n\n### Triples\n" + SEPARATOR.join(triple_line(t) for t in batch))
        return [{"role": "user", "content": content}]

    def cache_key(self, document_text: str, batch: list[TripleItem]) -> str:
        return self.key({"document_sha256": sha256_hex(document_text),
                         "triples": [[t.triple_id, triple_line(t)] for t in batch]})

    def is_cached(self, document_text: str, batch: list[TripleItem]) -> bool:
        return self.has(self.cache_key(document_text, batch))

    def _errors(self, batch: list[TripleItem], code: str, answer: Answer | None = None) -> list[Judgement]:
        extra = {"cached": answer.cached, "model_version": answer.model_version} if answer else {}
        return [Judgement(item_id=t.triple_id, rater=self.endpoint.name, status="ERROR", error=code, **extra)
                for t in batch]

    def judge_batch(self, document_text: str, batch: list[TripleItem]) -> list[Judgement]:
        key = self.cache_key(document_text, batch)
        answer = self.ask(key, lambda: self.messages(document_text, batch))
        if isinstance(answer, str):
            return self._errors(batch, answer if answer == "NO_CLIENT" else "JUDGE_" + answer)
        parsed = parse_answer(answer.text, len(batch))
        if isinstance(parsed, str):
            self.reject(answer, parsed, document_version_id=batch[0].document_version_id,
                        triple_ids=[t.triple_id for t in batch])
            return self._errors(batch, parsed, answer)
        self.keep(key, answer)
        scores, analyses = parsed
        return [Judgement(item_id=t.triple_id, rater=self.endpoint.name, status="OK", score=score, rationale=analysis,
                          cached=answer.cached, model_version=answer.model_version)
                for t, score, analysis in zip(batch, scores, analyses, strict=True)]


def plan_requests(judge: ClaimJudge, triples: list[TripleItem], texts: dict[str, str], k: int) -> dict[str, int]:
    """Calls needed for these triples: total and not yet cached (= requests a run would send)."""
    all_batches = batches(triples, k)
    cached = sum(judge.is_cached(texts[b[0].document_version_id], b) for b in all_batches)
    return {"documents": len({t.document_version_id for t in triples}), "triples": len(triples),
            "calls": len(all_batches), "cached": cached, "requests": len(all_batches) - cached}


def judge_triples(judge: ClaimJudge, triples: list[TripleItem], texts: dict[str, str], k: int,
                  *, on_batch: Any = None, workers: int = 1) -> list[Judgement]:
    """Judge every batch; the result keeps batch order. `on_batch(results)` runs in this thread after each call."""
    missing = sorted({t.document_version_id for t in triples} - set(texts))
    if missing:
        raise ValueError(f"no document text for {missing}")
    results = run_parallel(lambda b: judge.judge_batch(texts[b[0].document_version_id], b), batches(triples, k),
                           workers=workers, on_result=on_batch)
    return [r for batch in results for r in batch]
