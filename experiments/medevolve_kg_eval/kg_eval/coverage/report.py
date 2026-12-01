"""Coverage per judge (R_new on G_0, recovered on G_T; micro and MINE's macro), MINE-1 on Module 2's output with
the funnel of R_new, agreement between judges, and judges against the human pairs."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
from typing import Any, Iterable

from kg_eval.core.endpoints import HUMAN
from kg_eval.core.stats import cohen_kappa, fmt, pct, phi
from kg_eval.coverage.facts import FactItem
from kg_eval.coverage.judge import Rows, ok_score


def _macro(shares: list[float]) -> float | None:
    return round(sum(shares) / len(shares), 2) if shares else None


def coverage_of(facts: list[FactItem], rows: Rows, contexts: dict[str, dict[str, Any]]) -> dict[str, Any]:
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
            g0 = ok_score(rows, f"G0:{f.fact_id}")
            if g0 is None:
                g0_errors += f"G0:{f.fact_id}" in rows
                continue
            g0_scored += 1
            if g0 == 1:
                g0_one += 1
                continue
            gt = ok_score(rows, f"GT:{f.fact_id}")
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
        per_doc[doc] = {"facts": len(items), "r_new": d_new, "recovered": d_rec, "coverage": pct(d_rec, d_new)}
    return {
        "facts": len(facts),
        "g0_scored": g0_scored,
        "g0_errors": g0_errors,
        "already_represented": g0_one,
        "already_represented_pct": pct(g0_one, g0_scored),
        "r_new": r_new,
        "gt_errors": gt_errors,
        "gt_missing": gt_missing,
        "recovered": recovered,
        # Recovered although the context holds no triple the update added: a sign that the G_0 pass missed the
        # fact (retrieval ranks differ between the graphs), not the update's work.
        "recovered_without_added_triple_in_context": recovered_without_added,
        "coverage_micro": pct(recovered, r_new),
        "coverage_macro": _macro([v["coverage"] for v in per_doc.values() if v["coverage"] is not None]),
        "documents_with_r_new": sum(1 for v in per_doc.values() if v["coverage"] is not None),
        "per_document": per_doc,
        "model_versions": sorted({j.model_version for j in rows.values() if j.model_version}),
    }


def mine1_report(facts: list[FactItem], rows: Rows) -> dict[str, Any]:
    """One rater on M2: MINE-1's score (per-document share of facts scored 1, averaged over documents) and the
    funnel over this rater's R_new: is a new fact in Module 2's output (M2) and in G_T?"""
    by_doc: dict[str, list[int]] = defaultdict(list)
    for f in facts:
        s = ok_score(rows, f"M2:{f.fact_id}")
        if s is not None:
            by_doc[f.document_version_id].append(s)
    scored = sum(len(v) for v in by_doc.values())
    funnel: Counter = Counter()
    for f in facts:
        if ok_score(rows, f"G0:{f.fact_id}") != 0:
            continue
        m2, gt = ok_score(rows, f"M2:{f.fact_id}"), ok_score(rows, f"GT:{f.fact_id}")
        if m2 is None or gt is None:
            funnel["incomplete"] += 1
            continue
        funnel[("extracted" if m2 else "not_extracted") + ("_in_kg" if gt else "_not_in_kg")] += 1
    r_new = sum(v for k, v in funnel.items() if k != "incomplete")
    extracted = funnel["extracted_in_kg"] + funnel["extracted_not_in_kg"]
    return {
        "scored": scored,
        "errors": sum(1 for f in facts if f"M2:{f.fact_id}" in rows and ok_score(rows, f"M2:{f.fact_id}") is None),
        "mine1_micro": pct(sum(sum(v) for v in by_doc.values()), scored),
        "mine1_macro": _macro([100 * sum(v) / len(v) for v in by_doc.values()]),
        "per_document": {d: {"facts": len(v), "recovered": sum(v)} for d, v in sorted(by_doc.items())},
        "r_new_funnel": {"r_new": r_new, **{k: funnel.get(k, 0) for k in (
            "extracted_in_kg", "extracted_not_in_kg", "not_extracted_in_kg", "not_extracted_not_in_kg", "incomplete")}},
        "r_new_extracted_pct": pct(extracted, r_new),
        "extracted_kept_in_kg_pct": pct(funnel["extracted_in_kg"], extracted),
    }


def agreement(a: Rows, b: Rows, keys: Iterable[str]) -> dict[str, Any]:
    pairs = [(x, y) for k in keys if (x := ok_score(a, k)) is not None and (y := ok_score(b, k)) is not None]
    kappa = cohen_kappa([bool(x) for x, _ in pairs], [bool(y) for _, y in pairs]) if pairs else None
    return {"n": len(pairs), "agreement": pct(sum(x == y for x, y in pairs), len(pairs)),
            "kappa": None if kappa is None else round(kappa, 3), "correlation": phi(pairs)}


def score_report(facts: list[FactItem], raters: dict[str, Rows], contexts: dict[str, dict[str, Any]], *,
                 excluded: Iterable[str] = ()) -> dict[str, Any]:
    """`excluded`: facts the manual check removed (keep=0); they leave every denominator."""
    drop = set(excluded)
    kept = [f for f in facts if f.fact_id not in drop]
    llm = {r: rows for r, rows in sorted(raters.items()) if r != HUMAN}
    report: dict[str, Any] = {
        "documents": len({f.document_version_id for f in kept}),
        "facts": len(kept),
        "facts_excluded_by_check": len(facts) - len(kept),
        "coverage": {r: coverage_of(kept, rows, contexts) for r, rows in llm.items()},
        "judge_agreement": [],
    }
    with_m2 = any(k.startswith("M2:") for rows in llm.values() for k in rows)
    for a, b in combinations(sorted(llm), 2):
        row = {"a": a, "b": b}
        for graph in ("G0", "GT", "M2") if with_m2 else ("G0", "GT"):
            row[graph] = agreement(llm[a], llm[b], [f"{graph}:{f.fact_id}" for f in kept])
        report["judge_agreement"].append(row)
    if with_m2:
        report["mine1_module2"] = {r: mine1_report(kept, rows) for r, rows in llm.items()}
    if HUMAN in raters:
        keys = sorted(raters[HUMAN])
        report["vs_human"] = {r: agreement(raters[HUMAN], rows, keys) for r, rows in llm.items()}
        report["human_pairs"] = len(keys)
    return report


def render_markdown(report: dict[str, Any], *, title: str = "KG update coverage (MINE protocol)") -> str:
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
