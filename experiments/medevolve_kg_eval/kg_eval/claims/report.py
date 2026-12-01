"""MedKGent's three results: validity per rater (overall and per relation), each LLM against the human labels,
and pairwise Cohen's kappa."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
from typing import Any

from kg_eval.claims.triples import TripleItem, triples_of
from kg_eval.core.endpoints import HUMAN
from kg_eval.core.scale import VALID_THRESHOLD, Judgement, rubric, score_counts
from kg_eval.core.stats import against_reference, cohen_kappa, fmt, pct

Rows = dict[str, Judgement]


def validity(triples: list[TripleItem], rows: Rows) -> dict[str, Any]:
    """One rater: validity (% of scored triples with score ≥ 2) overall and per relation, score counts."""
    scored = [(t, rows[t.triple_id]) for t in triples if t.triple_id in rows and rows[t.triple_id].status == "OK"]
    errors = sum(1 for t in triples if t.triple_id in rows and rows[t.triple_id].status == "ERROR")
    by_relation: dict[str, list[bool]] = defaultdict(list)
    for t, j in scored:
        by_relation[t.relation].append(bool(j.valid))
    return {
        "triples": len(triples),
        "scored": len(scored),
        "errors": errors,
        "missing": len(triples) - len(scored) - errors,
        "validity": pct(sum(bool(j.valid) for _, j in scored), len(scored)),
        "mean_score": round(sum(int(j.score or 0) for _, j in scored) / len(scored), 3) if scored else None,
        "scores": score_counts(j.score for _, j in scored),
        "by_relation": {rel: {"n": len(v), "validity": pct(sum(v), len(v))} for rel, v in sorted(by_relation.items())},
        "model_versions": sorted({j.model_version for _, j in scored if j.model_version}),
    }


def paired(a: Rows, b: Rows, ids: list[str]) -> list[tuple[bool, bool]]:
    """(valid by a, valid by b) for the triples both scored."""
    return [(bool(a[i].valid), bool(b[i].valid)) for i in ids
            if i in a and i in b and a[i].status == "OK" and b[i].status == "OK"]


def pairwise_kappa(raters: dict[str, Rows], ids: list[str]) -> list[dict[str, Any]]:
    """Cohen's kappa on validity for every pair of raters, over the triples both scored."""
    out = []
    for a, b in combinations(sorted(raters), 2):
        pairs = paired(raters[a], raters[b], ids)
        out.append({"a": a, "b": b, "n": len(pairs),
                    "kappa": cohen_kappa([x for x, _ in pairs], [y for _, y in pairs]) if pairs else None})
    return out


def score_report(triples: list[TripleItem], raters: dict[str, Rows],
                 *, human_documents: list[str] | None = None) -> dict[str, Any]:
    """(2) and (3) use only the triples of the human subset when there is a human rater, so every rater is
    compared on the same triples."""
    ids = [t.triple_id for t in triples]
    report: dict[str, Any] = {
        "valid_threshold": VALID_THRESHOLD,
        "rubric": rubric(),
        "documents": len({t.document_version_id for t in triples}),
        "triples": len(triples),
        "relations": dict(sorted(Counter(t.relation for t in triples).items())),
        "validity": {},
    }
    human_triples = triples_of(triples, human_documents) if human_documents is not None else triples
    for rater, rows in sorted(raters.items()):
        report["validity"][rater] = validity(human_triples if rater == HUMAN else triples, rows)
    if HUMAN in raters:
        hid = [t.triple_id for t in human_triples]
        report["human_subset"] = {"documents": len({t.document_version_id for t in human_triples}), "triples": len(hid)}
        report["vs_human"] = {r: against_reference(paired(raters[HUMAN], rows, hid))
                              for r, rows in sorted(raters.items()) if r != HUMAN}
        report["llm_validity_on_human_subset"] = {r: validity(human_triples, rows)["validity"]
                                                  for r, rows in sorted(raters.items()) if r != HUMAN}
        report["pairwise_kappa"] = pairwise_kappa(raters, hid)
    else:
        report["pairwise_kappa"] = pairwise_kappa(raters, ids)
    return report


def render_markdown(report: dict[str, Any], *, title: str = "Claim precision (MedKGent protocol)") -> str:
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
