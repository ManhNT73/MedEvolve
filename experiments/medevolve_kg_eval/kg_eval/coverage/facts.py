"""Reference facts: MINE's generator, the facts file, and the optional manual check (MINE: "We manually verify
that the 15 facts are accurate and contained in the article"; a fact marked keep=0 leaves every denominator)."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field

from kg_eval.core.model import PromptedModel, strip_think
from kg_eval.core.store import read_json, read_sheet, write_json, write_sheet
from medevolve.domain.hashing import sha256_hex, stable_hash


class FactItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str
    document_version_id: str
    no: int = Field(ge=1)
    text: str = Field(min_length=1)


def fact_id_for(document_version_id: str, no: int, text: str) -> str:
    return "F-" + stable_hash([document_version_id, no, text])[:16]


_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def parse_facts(raw: str, n: int) -> list[str] | str:
    """The first n facts of MINE's answer `[ "info1", ..., "info15" ]`, or an error code. The list may be JSON or a
    Python literal, inside a code fence or after other text. Blank and repeated facts are dropped; fewer than n
    facts is an error (a longer list keeps its first n)."""
    text = _FENCE.sub("", strip_think(raw).strip()).strip()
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
    if len(facts) < n:
        return "FACT_COUNT_SHORT"
    return facts[:n]


class FactGenerator(PromptedModel):
    task = "mine-facts"  # cache identity: unchanged since the first runs, so their caches stay valid
    default_prompt = "mine-facts-v1"

    def __init__(self, endpoint, client, cache, *, n: int, prompt_version: str | None = None, on_reject=None):
        super().__init__(endpoint, client, cache, prompt_version=prompt_version, on_reject=on_reject)
        self.n = n

    def identity(self) -> dict[str, Any]:
        return {**super().identity(), "n": self.n}

    def messages(self, document_text: str) -> list[dict[str, str]]:
        return [{"role": "user", "content": self.prompt.rstrip() + "\n\n" + document_text.strip()}]

    def cache_key(self, document_text: str) -> str:
        return self.key({"document_sha256": sha256_hex(document_text)})

    def is_cached(self, document_text: str) -> bool:
        return self.has(self.cache_key(document_text))

    def generate(self, document_version_id: str, document_text: str) -> dict[str, Any]:
        """{"document_version_id", "status": OK|ERROR, "facts": [FactItem...], "error", "cached", "model_version"}"""
        key = self.cache_key(document_text)
        out: dict[str, Any] = {"document_version_id": document_version_id, "facts": [], "error": None,
                               "cached": False, "model_version": None}
        answer = self.ask(key, lambda: self.messages(document_text))
        if isinstance(answer, str):
            return {**out, "status": "ERROR", "error": answer}
        out.update(cached=answer.cached, model_version=answer.model_version)
        parsed = parse_facts(answer.text, self.n)
        if isinstance(parsed, str):
            self.reject(answer, parsed, document_version_id=document_version_id)
            return {**out, "status": "ERROR", "error": parsed}
        self.keep(key, answer)
        facts = [FactItem(fact_id=fact_id_for(document_version_id, i, t), document_version_id=document_version_id,
                          no=i, text=t) for i, t in enumerate(parsed, start=1)]
        return {**out, "status": "OK", "facts": facts}


def load_facts(path: str | Path) -> tuple[list[FactItem], dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return [], {}
    data = read_json(path)
    return [FactItem.model_validate(f) for f in data["facts"]], data


FACT_SHEET_COLUMNS = ["doc", "no", "fact_id", "fact", "keep", "note"]


def export_fact_sheet(directory: str | Path, facts: list[FactItem], texts: dict[str, str]) -> dict[str, Any]:
    """`<dir>/documents/Dnn.txt`, `<dir>/facts.csv` (empty `keep` column) and `<dir>/manifest.json`."""
    directory = Path(directory)
    (directory / "documents").mkdir(parents=True, exist_ok=True)
    docs = sorted({f.document_version_id for f in facts})
    labels = {doc: f"D{i:02d}" for i, doc in enumerate(docs, start=1)}
    for doc in docs:
        (directory / "documents" / f"{labels[doc]}.txt").write_text(texts[doc], encoding="utf-8")
    write_sheet(directory / "facts.csv", FACT_SHEET_COLUMNS,
                ({"doc": labels[f.document_version_id], "no": f.no, "fact_id": f.fact_id, "fact": f.text, "keep": "",
                  "note": ""} for f in sorted(facts, key=lambda f: (labels[f.document_version_id], f.no))))
    manifest = {"documents": {label: doc for doc, label in labels.items()}, "facts": len(facts)}
    write_json(directory / "manifest.json", manifest)
    return manifest


def import_fact_sheet(path: str | Path, known_ids: Iterable[str]) -> dict[str, bool]:
    """{fact_id: keep} for the rows with keep 1 or 0 (blank = not checked)."""
    known, out = set(known_ids), {}
    for line_no, row in read_sheet(path):
        fid = row.get("fact_id", "")
        if fid not in known:
            raise ValueError(f"line {line_no}: unknown fact_id {fid!r}")
        keep = row.get("keep", "")
        if keep not in ("", "0", "1"):
            raise ValueError(f"line {line_no}: keep must be 1, 0 or blank, got {keep!r}")
        if keep:
            out[fid] = keep == "1"
    return out
