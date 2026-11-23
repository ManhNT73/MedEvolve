"""Module 4 — Enrichment Agent: turns extraction + alignment into atomic UpdateProposals (§7).

It never writes to the KG. Entry point: `EnrichmentService`.
"""

from medevolve.enrichment.config import EnrichmentPolicyConfig, load_policy_config
from medevolve.enrichment.decision_policy import DecisionPolicy, RuleBasedDecisionPolicy
from medevolve.enrichment.proposal_generator import BatchContext, EnrichmentRunResult, PendingItem, ProposalGenerator
from medevolve.enrichment.service import EnrichmentService

__all__ = [
    "BatchContext",
    "DecisionPolicy",
    "EnrichmentPolicyConfig",
    "EnrichmentRunResult",
    "EnrichmentService",
    "PendingItem",
    "ProposalGenerator",
    "RuleBasedDecisionPolicy",
    "load_policy_config",
]
