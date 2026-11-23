"""Module 4 service: run the generator, persist proposals, publish `proposal.created`.

Consumes `alignment.completed` (§12.1). In production the ledger upsert and the
outbox insert must share one PostgreSQL transaction (transactional outbox, §9.3).
"""

from __future__ import annotations

from medevolve.domain.events import ProposalCreated
from medevolve.domain.ports import KGSnapshotReader, Outbox, ProposalLedger
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment.config import EnrichmentPolicyConfig
from medevolve.enrichment.decision_policy import DecisionPolicy, RuleBasedDecisionPolicy
from medevolve.enrichment.proposal_generator import BatchContext, EnrichmentRunResult, ProposalGenerator


class EnrichmentService:
    """One instance per batch: the KG snapshot is fixed for the whole batch (§16.4 note)."""

    def __init__(
        self,
        kg: KGSnapshotReader,
        ledger: ProposalLedger,
        outbox: Outbox,
        *,
        policy: DecisionPolicy | None = None,
        config: EnrichmentPolicyConfig | None = None,
    ):
        if policy is not None and config is not None:
            raise ValueError("pass either policy or config, not both")
        self.kg = kg
        self.ledger = ledger
        self.outbox = outbox
        self.policy = policy or RuleBasedDecisionPolicy(config or EnrichmentPolicyConfig())
        self.generator = ProposalGenerator(self.policy)

    def propose(
        self, extraction: ExtractionResult, alignments: list[AlignmentResult], *, batch: BatchContext | None = None
    ) -> EnrichmentRunResult:
        result = self.generator.generate(extraction, alignments, self.kg, self.ledger, batch=batch)
        for proposal in result.new_proposals:
            stored, created = self.ledger.upsert(proposal)
            if created:
                event = ProposalCreated.from_proposal(stored)
                self.outbox.enqueue(event.event_type, stored.proposal_id, event.model_dump(mode="json"))
        return result

    def propose_batch(
        self, items: list[tuple[ExtractionResult, list[AlignmentResult]]]
    ) -> list[EnrichmentRunResult]:
        """One extraction batch B_t in acquisition order. Every item sees the whole batch, so a new
        concept is only proposed when no other candidate of the batch suggests an equivalent (paper §2)."""
        batch = BatchContext.build(items, self.policy)
        return [self.propose(extraction, alignments, batch=batch) for extraction, alignments in items]
