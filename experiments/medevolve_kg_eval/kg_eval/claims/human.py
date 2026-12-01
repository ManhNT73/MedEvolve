"""The human rater's sheet: the documents as text files and one CSV row per triple, with no LLM score."""

from __future__ import annotations

import random
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from kg_eval.claims.triples import TripleItem
from kg_eval.core.endpoints import HUMAN
from kg_eval.core.scale import VALID_THRESHOLD, Judgement, parse_human_score, rubric
from kg_eval.core.store import read_sheet, write_json, write_sheet
from medevolve.domain.hashing import stable_hash

SHEET_COLUMNS = ["doc", "no", "triple_id", "subject", "relation", "object", "score", "note"]


def export_human_sheet(directory: str | Path, triples: list[TripleItem], texts: dict[str, str],
                       documents: list[str], *, seed: str) -> dict[str, Any]:
    """`<dir>/documents/Dnn.txt` (full text), `<dir>/sheet.csv` (empty `score` column) and `<dir>/manifest.json`.
    Documents come in a seeded random order, triples in extraction order."""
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
    write_sheet(directory / "sheet.csv", SHEET_COLUMNS, rows)
    manifest = {"documents": {label: doc for doc, label in doc_labels.items()}, "triples": len(rows),
                "rubric": rubric(), "valid_threshold": VALID_THRESHOLD}
    write_json(directory / "manifest.json", manifest)
    return manifest


def import_human_sheet(path: str | Path, known_ids: Iterable[str]) -> tuple[list[Judgement], int]:
    """(scored rows as `human` judgements, number of rows left blank). Unknown ids or bad scores raise."""
    known = set(known_ids)
    out, blank = [], 0
    for line_no, row in read_sheet(path):
        tid = row.get("triple_id", "")
        if tid not in known:
            raise ValueError(f"line {line_no}: unknown triple_id {tid!r}")
        try:
            score = parse_human_score(row.get("score", ""))
        except ValueError as exc:
            raise ValueError(f"line {line_no}: {exc}") from exc
        if score is None:
            blank += 1
            continue
        out.append(Judgement(item_id=tid, rater=HUMAN, status="OK", score=score, rationale=row.get("note", "")))
    return out, blank
