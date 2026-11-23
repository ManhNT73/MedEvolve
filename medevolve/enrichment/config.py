"""Enrichment policy configuration (§16.3). Values are MVP starting points, not benchmarked."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.domain.enums import RESOLVABLE_MAPPING_TYPES, MappingType, MentionStrategy, RiskLevel, UpdateAction
from medevolve.domain.hashing import stable_hash

DEFAULT_MAPPING_TYPE_ACTIONS: dict[MappingType, MentionStrategy] = {
    MappingType.EXACT: MentionStrategy.LINK_OR_ENRICH_LEXICAL,
    MappingType.SYNONYM: MentionStrategy.LINK_OR_ENRICH_LEXICAL,
    MappingType.BROADER: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.NARROWER: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.RELATED: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.NIL: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.AMBIGUOUS: MentionStrategy.HUMAN_REVIEW,
    MappingType.COMPOSITE: MentionStrategy.HUMAN_REVIEW,
}

# §15.3 example risk policy (not clinically approved).
DEFAULT_BASE_RISK: dict[UpdateAction, RiskLevel] = {
    UpdateAction.LINK: RiskLevel.LOW,
    UpdateAction.LINK_RELATION: RiskLevel.MEDIUM,
    UpdateAction.ENRICH_LEXICAL: RiskLevel.LOW,
    UpdateAction.ENRICH_DESCRIPTION: RiskLevel.MEDIUM,
    UpdateAction.ENRICH_CLAIM: RiskLevel.MEDIUM,
    UpdateAction.CREATE_PROVISIONAL: RiskLevel.MEDIUM,
    UpdateAction.MERGE_LOCAL: RiskLevel.HIGH,
    UpdateAction.ATTACH_EVIDENCE: RiskLevel.LOW,
    UpdateAction.VERIFY_MORE: RiskLevel.MEDIUM,
    UpdateAction.HUMAN_REVIEW: RiskLevel.MEDIUM,
    UpdateAction.REJECT: RiskLevel.LOW,
    UpdateAction.NO_OP: RiskLevel.LOW,
}


class EnrichmentPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_name: str = "rule-based-baseline"
    policy_version: str = "enrichment-policy-v3"
    mapping_type_actions: dict[MappingType, MentionStrategy] = Field(
        default_factory=lambda: dict(DEFAULT_MAPPING_TYPE_ACTIONS)
    )
    default_term_type: str = "SYNONYM"
    # §5.3 MVP relation set — NOT final; must be agreed with domain experts (decision D4).
    allowed_predicates: list[str] = Field(
        default_factory=lambda: [
            "HAS_SYMPTOM",
            "PREVENTION",
            "TREATMENT_CONTEXT",
            "CONTRAINDICATION",
            "ADVERSE_EFFECT",
            "ASSOCIATION",
            "HAS_RISK_FACTOR",
        ]
    )
    # §8.4: diagnosis/treatment/drug/risk claims require human review in MVP.
    high_risk_predicates: list[str] = Field(
        default_factory=lambda: ["TREATMENT_CONTEXT", "CONTRAINDICATION", "ADVERSE_EFFECT", "HAS_RISK_FACTOR"]
    )
    # Module 2 2.0 assertion: how the source states a relation. Only these become KG claims; a
    # question or hypothesis is not reported knowledge. Placeholder until decision D4.
    storable_modalities: list[str] = Field(default_factory=lambda: ["ASSERTED", "POSSIBLE"])
    storable_statement_kinds: list[str] = Field(
        default_factory=lambda: ["DESCRIPTIVE", "REPORTED_CLAIM", "RECOMMENDATION"]
    )
    # Source-reported recommendations are stored with provenance but always reviewed (§8.4, D6).
    high_risk_statement_kinds: list[str] = Field(default_factory=lambda: ["RECOMMENDATION"])
    honor_alignment_requires_review: bool = True
    enable_local_merge_detection: bool = True
    base_risk: dict[UpdateAction, RiskLevel] = Field(default_factory=lambda: dict(DEFAULT_BASE_RISK))

    @model_validator(mode="after")
    def _invariants(self) -> EnrichmentPolicyConfig:
        missing = set(MappingType) - set(self.mapping_type_actions)
        if missing:
            raise ValueError(f"mapping_type_actions missing {sorted(missing)}")
        for mapping_type, strategy in self.mapping_type_actions.items():
            # Invariant: a candidate/related/NIL match must never become an exact link (§9.2 rule 4).
            if strategy is MentionStrategy.LINK_OR_ENRICH_LEXICAL and mapping_type not in RESOLVABLE_MAPPING_TYPES:
                raise ValueError(f"{mapping_type} cannot map to {strategy}: only EXACT/SYNONYM may be linked")
            # An exact match must not spawn a duplicate local concept.
            if strategy is MentionStrategy.CREATE_PROVISIONAL and mapping_type in RESOLVABLE_MAPPING_TYPES:
                raise ValueError(f"{mapping_type} cannot map to CREATE_PROVISIONAL")
        if not_storable := set(self.high_risk_statement_kinds) - set(self.storable_statement_kinds):
            raise ValueError(f"high_risk_statement_kinds not storable: {sorted(not_storable)}")
        if not_allowed := set(self.high_risk_predicates) - set(self.allowed_predicates):
            raise ValueError(f"high_risk_predicates not in allowed_predicates: {sorted(not_allowed)}")
        if missing_risk := set(UpdateAction) - set(self.base_risk):
            raise ValueError(f"base_risk missing {sorted(missing_risk)}")
        return self

    def config_hash(self) -> str:
        return stable_hash(self.model_dump(mode="json"))


def load_policy_config(path: str | Path) -> EnrichmentPolicyConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return EnrichmentPolicyConfig.model_validate(data.get("enrichment", data))
