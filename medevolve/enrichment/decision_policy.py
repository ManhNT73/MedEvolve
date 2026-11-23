"""Decision policies (§7.3).

MVP ships the rule-based baseline. A research variant (utility
E[ΔQ] − λR − μC) can implement the same `DecisionPolicy` protocol and be
compared on identical inputs, since every proposal logs its features.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from medevolve.domain.enums import (
    RESOLVABLE_MAPPING_TYPES,
    MentionStrategy,
    ReviewFlag,
    RiskLevel,
    UpdateAction,
)
from medevolve.domain.schemas import AlignmentResult
from medevolve.enrichment.config import EnrichmentPolicyConfig


@dataclass(frozen=True)
class StrategyDecision:
    strategy: MentionStrategy
    rule_id: str
    reason_codes: tuple[str, ...] = ()
    review_flags: tuple[str, ...] = ()


class DecisionPolicy(Protocol):
    name: str
    config: EnrichmentPolicyConfig

    def mention_strategy(self, alignment: AlignmentResult) -> StrategyDecision: ...

    def is_predicate_allowed(self, predicate: str) -> bool: ...

    def is_high_risk_predicate(self, predicate: str) -> bool: ...

    def is_storable_assertion(self, modality: str, statement_kind: str) -> bool: ...

    def is_high_risk_statement_kind(self, statement_kind: str) -> bool: ...

    def base_risk(self, action: UpdateAction) -> RiskLevel: ...


class RuleBasedDecisionPolicy:
    def __init__(self, config: EnrichmentPolicyConfig):
        self.config = config
        self.name = config.policy_name

    def mention_strategy(self, alignment: AlignmentResult) -> StrategyDecision:
        mapping_type = alignment.mapping_type
        strategy = self.config.mapping_type_actions[mapping_type]
        # Defence in depth (config already validates this).
        if strategy is MentionStrategy.LINK_OR_ENRICH_LEXICAL and mapping_type not in RESOLVABLE_MAPPING_TYPES:
            raise AssertionError(f"policy would link a {mapping_type} mapping")
        flags: list[str] = []
        if alignment.requires_review and self.config.honor_alignment_requires_review:
            flags.append(ReviewFlag.UPSTREAM_REVIEW_REQUESTED)
        return StrategyDecision(
            strategy=strategy,
            rule_id=f"mapping:{mapping_type.value}->{strategy.value}",
            reason_codes=(f"MAPPING_{mapping_type.value}",),
            review_flags=tuple(flags),
        )

    def is_predicate_allowed(self, predicate: str) -> bool:
        return predicate in self.config.allowed_predicates

    def is_high_risk_predicate(self, predicate: str) -> bool:
        return predicate in self.config.high_risk_predicates

    def is_storable_assertion(self, modality: str, statement_kind: str) -> bool:
        return modality in self.config.storable_modalities and statement_kind in self.config.storable_statement_kinds

    def is_high_risk_statement_kind(self, statement_kind: str) -> bool:
        return statement_kind in self.config.high_risk_statement_kinds

    def base_risk(self, action: UpdateAction) -> RiskLevel:
        return self.config.base_risk[action]
