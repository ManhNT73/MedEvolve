"""Entity-alignment metrics (§17.4) over gold rows in the §17.2 format.

* Accuracy@1 and Recall@k — on gold rows with an EXACT/SYNONYM mapping and a gold URI.
* Macro-F1 over mapping labels, with a confusion matrix.
* NIL precision / recall / F1.
* False exact-match rate — share of predicted EXACT/SYNONYM links whose gold is not the same
  equivalence (wrong target, or the gold is not an equivalence at all).

Numbers from synthetic, author-labelled rows only check the plumbing; they are not evidence of
alignment quality (that needs expert gold, §17.2, D9).
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from medevolve.domain.enums import RESOLVABLE_MAPPING_TYPES, MappingType
from medevolve.domain.schemas import AlignmentResult


class GoldAlignment(BaseModel):
    """One gold row (§17.2, alignment part)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    instance_id: str
    language: str
    source_text: str
    entity_mention: str
    entity_type: str
    mesh_snapshot_id: str
    kg_revision_before: int = Field(ge=0)
    gold_mapping_type: MappingType
    gold_mesh_uri: str | None = None
    adjudication_status: str
    notes: str = ""


def _f1(p: float, r: float) -> float:
    return 2 * p * r / (p + r) if p + r else 0.0


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def evaluate(pairs: list[tuple[GoldAlignment, AlignmentResult]], ks: tuple[int, ...] = (1, 5, 10)) -> dict[str, Any]:
    linkable = [(g, p) for g, p in pairs if g.gold_mapping_type in RESOLVABLE_MAPPING_TYPES and g.gold_mesh_uri]
    acc1 = sum(p.mapping_type in RESOLVABLE_MAPPING_TYPES and p.selected_target_uri == g.gold_mesh_uri for g, p in linkable)
    recall = {}
    for k in ks:
        hit = 0
        for g, p in linkable:
            ranked = sorted(p.candidates, key=lambda c: (c.retrieval_rank or 10**9))
            hit += g.gold_mesh_uri in {c.target_uri for c in ranked[:k]}
        recall[f"recall@{k}"] = _ratio(hit, len(linkable))

    labels = sorted({g.gold_mapping_type for g, _ in pairs} | {p.mapping_type for _, p in pairs}, key=lambda m: m.value)
    confusion: dict[str, Counter[str]] = {m.value: Counter() for m in labels}
    for g, p in pairs:
        confusion[g.gold_mapping_type.value][p.mapping_type.value] += 1
    per_label = {}
    for m in labels:
        tp = confusion[m.value][m.value]
        pred = sum(confusion[g][m.value] for g in confusion)
        gold = sum(confusion[m.value].values())
        prec, rec = (tp / pred if pred else 0.0), (tp / gold if gold else 0.0)
        per_label[m.value] = {"precision": round(prec, 4), "recall": round(rec, 4), "f1": round(_f1(prec, rec), 4),
                              "support": gold, "predicted": pred}
    macro = round(sum(v["f1"] for v in per_label.values()) / len(per_label), 4) if per_label else None
    nil = per_label.get(MappingType.NIL.value, {"precision": 0.0, "recall": 0.0, "f1": 0.0, "support": 0, "predicted": 0})

    predicted_links = [(g, p) for g, p in pairs if p.mapping_type in RESOLVABLE_MAPPING_TYPES]
    false_exact = sum(
        not (g.gold_mapping_type in RESOLVABLE_MAPPING_TYPES and g.gold_mesh_uri == p.selected_target_uri)
        for g, p in predicted_links
    )
    return {
        "n": len(pairs),
        "gold_adjudication_status": dict(Counter(g.adjudication_status for g, _ in pairs)),
        "linkable_gold": len(linkable),
        "accuracy@1": _ratio(acc1, len(linkable)),
        **recall,
        "label_macro_f1": macro,
        "per_label": per_label,
        "nil": {"precision": nil["precision"], "recall": nil["recall"], "f1": nil["f1"]},
        "predicted_equivalences": len(predicted_links),
        "false_exact_match_rate": _ratio(false_exact, len(predicted_links)),
        "review_rate": _ratio(sum(p.requires_review for _, p in pairs), len(pairs)),
        "confusion": {gold: dict(row) for gold, row in confusion.items()},
    }


def load_gold(data: dict[str, Any]) -> list[GoldAlignment]:
    return [GoldAlignment.model_validate(row) for row in data["rows"]]


def request_for_gold(row: GoldAlignment, *, max_context_chars: int = 600):
    """The mention as Module 2 would hand it over: first occurrence in the source text, with context."""
    from medevolve.alignment.inputs import AlignmentRequest, context_window

    start = row.source_text.find(row.entity_mention)
    if start < 0:
        raise ValueError(f"{row.instance_id}: mention not found in source_text")
    context, offset = context_window(row.source_text, start, start + len(row.entity_mention), max_context_chars)
    return AlignmentRequest(
        extraction_run_id=f"gold:{row.instance_id}",
        extraction_schema_version="1.0",
        document_version_id=f"gold:{row.instance_id}",
        mention_id=row.instance_id,
        surface=row.entity_mention,
        entity_type=row.entity_type,
        language=row.language,
        context=context,
        context_mention_start=offset,
        context_source="DOCUMENT_TEXT",
    )


def run_gold(service: Any, rows: list[GoldAlignment]) -> tuple[list[tuple[GoldAlignment, AlignmentResult]], list[str]]:
    """Align every gold row with an `AlignmentService`. Returns (pairs, ids of rows that failed)."""
    from medevolve.alignment.adjudication import AdjudicationFailed

    pairs, failed = [], []
    for row in rows:
        if row.mesh_snapshot_id != service.mesh.snapshot_id:
            raise ValueError(f"{row.instance_id} is labelled against {row.mesh_snapshot_id}, not {service.mesh.snapshot_id}")
        try:
            record, _ = service.align_one(request_for_gold(row, max_context_chars=service.config.adjudication.agent.max_context_chars))
        except AdjudicationFailed:
            failed.append(row.instance_id)
            continue
        pairs.append((row, record.result))
    return pairs, failed
