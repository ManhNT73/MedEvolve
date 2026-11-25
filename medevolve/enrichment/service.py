"""Module 4 service: run the generator, persist proposals, publish `proposal.created`.

Consumes `alignment.completed` (§12.1). In production the ledger upsert and the
outbox insert must share one PostgreSQL transaction (transactional outbox, §9.3).
"""

from __future__ import annotations

from medevolve.domain.events import ProposalCreated
from medevolve.domain.ports import KGSnapshotReader, Outbox, ProposalLedger
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment.agent import LLMEnrichmentAgent
from medevolve.enrichment.config import EnrichmentPolicyConfig
from medevolve.enrichment.decision_policy import DecisionPolicy, RuleBasedDecisionPolicy
from medevolve.enrichment.proposal_generator import BatchContext, EnrichmentRunResult, ProposalGenerator
from medevolve.llm import ChatClient, ResponseCache, chat_client_for


class EnrichmentService:
    """One instance per batch: the KG snapshot is fixed for the whole batch (§16.4 note), and so is the
    agent's call budget (`agent.max_model_calls_per_batch`).

    With `config.agent` set, the LLM enrichment agent decides concept identity before a new concept is
    proposed; `chat_client` (default: built from the config, key from env) and `cache` (default:
    in memory) can be injected, e.g. a capped client and a file cache shared with Module 3.
    """

    def __init__(
        self,
        kg: KGSnapshotReader,
        ledger: ProposalLedger,
        outbox: Outbox,
        *,
        policy: DecisionPolicy | None = None,
        config: EnrichmentPolicyConfig | None = None,
        chat_client: ChatClient | None = None,
        cache: ResponseCache | None = None,
    ):
        if policy is not None and config is not None:
            raise ValueError("pass either policy or config, not both")
        self.kg = kg
        self.ledger = ledger
        self.outbox = outbox
        self.policy = policy or RuleBasedDecisionPolicy(config or EnrichmentPolicyConfig())
        agent_config = self.policy.config.agent
        self.agent = None
        if agent_config is not None:
            self.agent = LLMEnrichmentAgent(chat_client or chat_client_for(agent_config), agent_config, cache=cache)
        self.generator = ProposalGenerator(self.policy, agent=self.agent)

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
        concept is only proposed when no other candidate of the batch suggests an equivalent (paper §2).
        Items are persisted one by one, so the agent sees the concepts earlier items proposed."""
        batch = BatchContext.build(items, self.policy)
        return [self.propose(extraction, alignments, batch=batch) for extraction, alignments in items]
