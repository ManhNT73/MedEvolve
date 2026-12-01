"""Percentages, agreement between raters, and estimates. Kappa variants come from
`medevolve.evaluation.kg_rule_metrics` so every report of the project uses the same formulas."""

from __future__ import annotations

import math
from typing import Any

from medevolve.evaluation.kg_rule_metrics import (
    cohen_kappa_binary as cohen_kappa,
    fleiss_kappa,
    gwet_ac1_binary as gwet_ac1,
    weighted_kappa,
)

__all__ = ["against_reference", "as_pct", "cohen_kappa", "fleiss_kappa", "fmt", "gwet_ac1", "pct", "phi",
           "stratified_estimate", "weighted_kappa"]


def pct(num: float, den: float) -> float | None:
    """100 · num / den, two decimals; None when den is 0."""
    return round(100 * num / den, 2) if den else None


def as_pct(fraction: float | None) -> float | None:
    return None if fraction is None else round(100 * fraction, 2)


def phi(pairs: list[tuple[int, int]]) -> float | None:
    """Pearson correlation of two 0/1 series (MINE reports the judge–human correlation)."""
    n = len(pairs)
    if not n:
        return None
    mx, my = sum(x for x, _ in pairs) / n, sum(y for _, y in pairs) / n
    cov = sum((x - mx) * (y - my) for x, y in pairs)
    vx, vy = sum((x - mx) ** 2 for x, _ in pairs), sum((y - my) ** 2 for _, y in pairs)
    return round(cov / math.sqrt(vx * vy), 3) if vx and vy else None


def against_reference(pairs: list[tuple[bool, bool]]) -> dict[str, Any]:
    """Precision / recall / F1 of the predictions with the reference as the truth (pairs = (reference,
    prediction)); positive class = True."""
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
    return {"n": len(pairs), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": as_pct(precision), "recall": as_pct(recall), "f1": as_pct(f1),
            "accuracy": pct(tp + tn, len(pairs))}


def stratified_estimate(valid: dict[str, list[bool]], sizes: dict[str, int]) -> dict[str, Any]:
    """Population share Σ W_h p_h of a stratified sample and its 95% CI (normal approximation, finite
    population correction). `valid`: stratum -> labels of its sampled items; `sizes`: stratum -> population."""
    total = sum(sizes[s] for s in valid if valid[s])
    if not total:
        return {"estimate": None, "ci95": None}
    est, var = 0.0, 0.0
    for s, v in valid.items():
        if not v:
            continue
        w, n, big_n = sizes[s] / total, len(v), sizes[s]
        p = sum(v) / n
        est += w * p
        if n > 1:
            var += w * w * p * (1 - p) / (n - 1) * (1 - n / big_n)
    half = 1.96 * math.sqrt(var)
    return {"estimate": as_pct(est), "ci95": [as_pct(max(0.0, est - half)), as_pct(min(1.0, est + half))]}


def fmt(x: Any) -> str:
    """A number for a Markdown table: '—' for None, two decimals (three below 1, for agreement statistics)."""
    if x is None:
        return "—"
    if isinstance(x, float):
        return f"{x:.2f}" if abs(x) >= 1 or x == 0 else f"{x:.3f}"
    return str(x)
