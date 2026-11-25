"""Paper metrics (§2 "Experimental Setup and Metrics").

* N_con — final active local concepts: LocalConcept records ACTIVE (or NEEDS_REVALIDATION) at the
  end of the run and created by it (fixture seed data is reported apart; the paper starts at H_0 = ∅).
* N_rel — new medical relations: active MedicalClaim records created by the run. Typed concept
  relations (LINK_RELATION) and identity links are reported separately; they are ontology mappings.
* A_align — alignment accuracy on annotated mentions: a prediction is the MeSH identifier of an
  EXACT/SYNONYM alignment to a MeSH record, or NIL (no MeSH identity: NIL, BROADER, NARROWER,
  RELATED, or an equivalence to a *local* concept). Correct MeSH identifiers and correct NIL count
  as correct; missing or deferred predictions count as errors. Deferred = the aligner committed to
  no answer (AMBIGUOUS, COMPOSITE, or an ABSTAINED adjudication); a committed answer that merely
  carries a review flag is still a prediction. Deferred and missing are reported separately.

Synthetic fixtures only exercise the plumbing; real numbers need the annotated sets of the paper.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from medevolve.domain.enums import RESOLVABLE_MAPPING_TYPES, AlignmentStatus, MappingType, RefKind
from medevolve.domain.evolution import VISIBLE_STATUSES, EdgeType, NodeLabel
from medevolve.domain.schemas import AlignmentResult
from medevolve.persistence.graph_memory import GraphState

NIL = "NIL"
_VISIBLE = {s.value for s in VISIBLE_STATUSES}


def graph_counts(state: GraphState) -> dict[str, int]:
    def count_nodes(label: NodeLabel, *, seeded: bool) -> int:
        return sum(
            1 for (lbl, _), p in state.nodes.local.items()  # only local labels are counted
            if lbl == label.value and p.get("record_status", "ACTIVE") in _VISIBLE and bool(p.get("seeded")) is seeded
        )

    def count_edges(etype: EdgeType) -> int:
        return sum(1 for (et, _, _), p in state.edges.local.items()
                   if et == etype.value and p.get("record_status", "ACTIVE") in _VISIBLE and not p.get("seeded"))

    return {
        "N_con": count_nodes(NodeLabel.LOCAL_CONCEPT, seeded=False),
        "N_rel": count_nodes(NodeLabel.MEDICAL_CLAIM, seeded=False),
        "typed_relations": count_edges(EdgeType.CONCEPT_RELATION),
        "identity_links": count_edges(EdgeType.DENOTES),
        "lexical_terms": count_nodes(NodeLabel.LEXICAL_TERM, seeded=False),
        "descriptions": count_nodes(NodeLabel.DESCRIPTION, seeded=False),
        "seed_local_concepts": count_nodes(NodeLabel.LOCAL_CONCEPT, seeded=True),
        "seed_claims": count_nodes(NodeLabel.MEDICAL_CLAIM, seeded=True),
        "kg_revision": state.revision,
    }


class GoldMention(BaseModel):
    """One annotated mention: the MeSH identifier it denotes, or NIL."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    document_version_id: str
    mention_id: str
    language: str
    gold: str  # "mesh:<ID>" or "NIL"


PredictionStatus = Literal["PREDICTED", "DEFERRED", "MISSING"]


@dataclass(frozen=True)
class AlignmentPrediction:
    value: str | None
    status: PredictionStatus


def alignment_prediction(result: AlignmentResult | None) -> AlignmentPrediction:
    if result is None:
        return AlignmentPrediction(None, "MISSING")
    if result.alignment_status is AlignmentStatus.ABSTAINED or result.mapping_type in (
        MappingType.AMBIGUOUS, MappingType.COMPOSITE
    ):
        return AlignmentPrediction(None, "DEFERRED")
    target = result.target_ref
    if result.mapping_type in RESOLVABLE_MAPPING_TYPES and target is not None and target.kind is RefKind.MESH_RECORD:
        return AlignmentPrediction(target.id, "PREDICTED")
    return AlignmentPrediction(NIL, "PREDICTED")


def alignment_accuracy(
    gold: list[GoldMention], predictions: dict[tuple[str, str], AlignmentResult]
) -> dict[str, Any]:
    """A_align per language and overall, with the error breakdown."""
    rows: dict[str, Counter[str]] = defaultdict(Counter)
    for g in gold:
        pred = alignment_prediction(predictions.get((g.document_version_id, g.mention_id)))
        for lang in (g.language, "all"):
            row = rows[lang]
            row["n"] += 1
            if pred.status == "PREDICTED":
                row["correct" if pred.value == g.gold else "wrong"] += 1
                if g.gold == NIL:
                    row["gold_nil"] += 1
            else:
                row[pred.status.lower()] += 1
    return {
        lang: {
            "n": c["n"],
            "A_align": round(100 * c["correct"] / c["n"], 2) if c["n"] else None,
            "correct": c["correct"],
            "wrong": c["wrong"],
            "deferred": c["deferred"],
            "missing": c["missing"],
        }
        for lang, c in sorted(rows.items())
    }
