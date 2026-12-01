"""Validity per judge and stratum, the population estimate with its 95% CI, the majority of the LLM judges, and
agreement (pairwise Cohen κ, Gwet AC1, quadratic-weighted κ on the 0–3 scale; Fleiss κ with three judges or more)."""

from __future__ import annotations

from itertools import combinations
from typing import Any

from kg_eval.core.endpoints import HUMAN
from kg_eval.core.scale import VALID_THRESHOLD, Judgement, rubric, score_counts
from kg_eval.core.stats import cohen_kappa, fleiss_kappa, fmt, gwet_ac1, pct, stratified_estimate, weighted_kappa
from kg_eval.mapping.population import STRATA
from kg_eval.mapping.render import LinkItem


def score_report(items: list[LinkItem], raters: dict[str, dict[str, Judgement]],
                 sizes: dict[str, int]) -> dict[str, Any]:
    """`sizes`: population size per stratum (selection.json)."""
    ids = [it.link_id for it in items]
    by_stratum = {s: [it.link_id for it in items if it.stratum == s] for s in STRATA}
    report: dict[str, Any] = {"valid_threshold": VALID_THRESHOLD, "rubric": rubric(), "population": sizes,
                              "sample": {s: len(v) for s, v in by_stratum.items() if v}, "raters": {}}
    ok = {r: {i: j for i, j in rows.items() if j.status == "OK"} for r, rows in raters.items()}
    for rater, rows in sorted(raters.items()):
        scored = ok[rater]
        per, valid = {}, {}
        for s, sid in by_stratum.items():
            if not sid:
                continue
            v = [bool(scored[i].valid) for i in sid if i in scored]
            valid[s] = v
            per[s] = {"n": len(sid), "scored": len(v), "validity": pct(sum(v), len(v)),
                      "scores": score_counts(scored[i].score for i in sid if i in scored)}
        sample_scored = [bool(scored[i].valid) for i in ids if i in scored]
        report["raters"][rater] = {
            "scored": len(sample_scored),
            "errors": sum(1 for i in ids if i in rows and rows[i].status == "ERROR"),
            "missing": sum(1 for i in ids if i not in rows),
            "per_stratum": per,
            "sample_validity": pct(sum(sample_scored), len(sample_scored)),
            "population_validity": stratified_estimate(valid, sizes),
            "model_versions": sorted({j.model_version for j in scored.values() if j.model_version}),
        }
    llm = sorted(r for r in raters if r != HUMAN)
    common = [i for i in ids if all(i in ok[r] for r in llm)]
    if len(llm) >= 2 and common:
        majority = {i: sum(bool(ok[r][i].valid) for r in llm) * 2 > len(llm) for i in common}
        valid = {s: [majority[i] for i in sid if i in majority] for s, sid in by_stratum.items() if sid}
        report["majority"] = {"n": len(common), "raters": llm, "population_validity": stratified_estimate(valid, sizes),
                              "per_stratum": {s: pct(sum(v), len(v)) for s, v in valid.items()}}
    pairs = []
    for a, b in combinations(sorted(raters), 2):
        both = [i for i in ids if i in ok[a] and i in ok[b]]
        va, vb = [bool(ok[a][i].valid) for i in both], [bool(ok[b][i].valid) for i in both]
        sa, sb = [int(ok[a][i].score) for i in both], [int(ok[b][i].score) for i in both]
        pairs.append({"a": a, "b": b, "n": len(both), "agreement": pct(sum(x == y for x, y in zip(va, vb)), len(both)),
                      "cohen_kappa": cohen_kappa(va, vb), "gwet_ac1": gwet_ac1(va, vb),
                      "weighted_kappa_0_3": weighted_kappa(sa, sb)})
    report["pairwise"] = pairs
    if len(llm) >= 3 and common:
        report["fleiss_kappa"] = {"n": len(common), "raters": llm,
                                  "kappa": fleiss_kappa([[bool(ok[r][i].valid) for r in llm] for i in common])}
    return report


def render_markdown(report: dict[str, Any]) -> str:
    def est(e: dict[str, Any]) -> str:
        return "—" if e["estimate"] is None else f"{e['estimate']:.2f} [{e['ci95'][0]:.2f}, {e['ci95'][1]:.2f}]"

    strata = list(report["sample"])
    lines = ["# Mapping precision (alignment links)", "",
             "Population = alignment links of Δ (G_T − G_0); stratified random sample. A link is valid when its score "
             f"is ≥ {report['valid_threshold']}. Population validity = Σ W_h·p_h with 95% CI.", "",
             "| Stratum | Population | Sample |", "|---|---:|---:|"]
    lines += [f"| {s} | {report['population'][s]} | {report['sample'][s]} |" for s in strata]
    lines += ["", "## Validity per judge", "",
              "| Rater | Scored | Errors | Population validity % [95% CI] | " + " | ".join(strata) + " |",
              "|---|---:|---:|---|" + "---:|" * len(strata)]
    for r, v in report["raters"].items():
        cells = [fmt(v["per_stratum"].get(s, {}).get("validity")) for s in strata]
        lines.append(f"| {r} | {v['scored']} | {v['errors']} | {est(v['population_validity'])} | " + " | ".join(cells) + " |")
    if "majority" in report:
        m = report["majority"]
        cells = [fmt(m["per_stratum"].get(s)) for s in strata]
        lines.append(f"| majority of {len(m['raters'])} | {m['n']} | — | {est(m['population_validity'])} | "
                     + " | ".join(cells) + " |")
    lines += ["", "### Score distribution", "", "| Rater | Stratum | Correct | Likely C. | Likely I. | Incorrect |",
              "|---|---|---:|---:|---:|---:|"]
    for r, v in report["raters"].items():
        for s in strata:
            sc = v["per_stratum"].get(s, {}).get("scores")
            if sc:
                lines.append(f"| {r} | {s} | {sc['Correct']} | {sc['Likely Correct']} | {sc['Likely Incorrect']} | "
                             f"{sc['Incorrect']} |")
    lines += ["", "## Agreement (validity)", "", "| A | B | n | Agreement % | Cohen κ | Gwet AC1 | weighted κ (0–3) |",
              "|---|---|---:|---:|---:|---:|---:|"]
    for p in report["pairwise"]:
        lines.append(f"| {p['a']} | {p['b']} | {p['n']} | {fmt(p['agreement'])} | {fmt(p['cohen_kappa'])} | "
                     f"{fmt(p['gwet_ac1'])} | {fmt(p['weighted_kappa_0_3'])} |")
    if "fleiss_kappa" in report:
        f = report["fleiss_kappa"]
        lines += ["", f"Fleiss κ ({', '.join(f['raters'])}; n = {f['n']}): {fmt(f['kappa'])}"]
    versions = {r: v["model_versions"] for r, v in report["raters"].items() if v["model_versions"]}
    if versions:
        lines += ["", "Model versions reported by the endpoints: "
                  + "; ".join(f"{r}: {', '.join(v)}" for r, v in versions.items())]
    return "\n".join(lines) + "\n"
