"""Configurations compared in the paper (§2 "Experimental Setup and Metrics").

All variants share the LLM backbone/decoding settings of whatever modules use one, the document
order (same records, same cycles) and the MeSH release; only the named component changes.

* FULL           — MedEvolve as configured (Module 3 alignment, all validation gates, human review).
* WO_ALIGNMENT   — Module 3 replaced by exact lexical matching (`alignment.lexical_baseline`).
* WO_VALIDATION  — validation reduced to structural checks (`gate_profile=STRUCTURAL_ONLY_ABLATION`):
                   schema, anchors, provenance traceability, ontology constraints, graph integrity.
* SINGLE_AGENT   — one LLM doing extraction, alignment and the update decision in a single prompt.
                   Not implemented here: it needs its own prompt/parser and real model runs; it must
                   still go through Module 6 (structural guards) so that it cannot write MeSH.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from medevolve.validation.config import ValidationPolicyConfig


class Variant(StrEnum):
    FULL = "full"
    WO_ALIGNMENT = "wo_alignment"
    WO_VALIDATION = "wo_validation"
    SINGLE_AGENT = "single_agent"


def validation_config_for(variant: Variant, base: ValidationPolicyConfig) -> ValidationPolicyConfig:
    if variant is Variant.WO_VALIDATION:
        data = base.model_dump(mode="json")
        data["gate_profile"] = "STRUCTURAL_ONLY_ABLATION"
        data["policy_version"] = f"{base.policy_version}+structural-only-ablation"
        return ValidationPolicyConfig.model_validate(data)
    _require_implemented(variant)
    return base


def lexical_aligner(mesh: Any, alignment_config: Any = None):
    """Aligner of the WO_ALIGNMENT variant (live exact matching against the current KG)."""
    from medevolve.alignment.lexical_baseline import LexicalMatchAdjudicator, lexical_matching_config
    from medevolve.orchestration import ServiceAligner

    return ServiceAligner(mesh, config=lexical_matching_config(alignment_config), adjudicator=LexicalMatchAdjudicator())


def _require_implemented(variant: Variant) -> None:
    if variant is Variant.SINGLE_AGENT:
        raise NotImplementedError(
            "SINGLE_AGENT needs a single-prompt LLM baseline (extraction + alignment + decision) and real "
            "model runs; see docs/paper-alignment.md §4"
        )
