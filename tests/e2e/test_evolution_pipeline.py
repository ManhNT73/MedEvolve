"""Modules 4 -> 5 -> 6 on the demo batch (vi + zh) — milestone M5 DoD: E2E-01..05 (§18.3, §19)."""

import json
from collections import Counter
from pathlib import Path

from medevolve.domain.enums import ActorRole, ProposalStatus, RefKind, ReviewDecision, ReviewTaskKind, UpdateAction
from medevolve.domain.evolution import NodeLabel, UpdateKind
from medevolve.domain.refs import Ref
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment import EnrichmentService, load_policy_config
from medevolve.evolution import EvolutionPolicyConfig, GraphQueries, KGEvolutionService, StaleRevisionPolicy
from medevolve.persistence.graph_memory import InMemoryGraphStore
from medevolve.persistence.memory import (
    InMemoryAuditLog,
    InMemoryOutbox,
    InMemoryProcessedEvents,
    InMemoryProposalLedger,
    InMemoryReviewRepository,
    InMemoryUpdateEventRepository,
    InMemoryUpstreamStore,
    InMemoryValidationRepository,
)
from medevolve.validation import ReviewService, ValidationPolicyConfig, ValidationService, load_validation_config

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
DENGUE = Ref(kind=RefKind.MESH_RECORD, id="mesh:PLACEHOLDER_DENGUE")


class Demo:
    def __init__(self, *, policy: StaleRevisionPolicy = StaleRevisionPolicy.REBASE_IF_DISJOINT, approve: bool = True):
        config = load_validation_config(ROOT / "configs" / "validation_policy.yaml")
        self.validation_config = ValidationPolicyConfig.model_validate(
            {**config.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": ["TIER_DEMO_TRUSTED"]})
        self.enrichment_config = load_policy_config(ROOT / "configs" / "enrichment_policy.yaml")
        self.graph = InMemoryGraphStore.from_json_file(FIXTURES / "enrichment" / "kg_snapshot.json")
        self.upstream = InMemoryUpstreamStore.from_json_file(FIXTURES / "validation" / "upstream_demo.json")
        self.ledger, self.outbox, self.processed = InMemoryProposalLedger(), InMemoryOutbox(), InMemoryProcessedEvents()
        self.validations, self.reviews, self.audit = (
            InMemoryValidationRepository(), InMemoryReviewRepository(), InMemoryAuditLog())
        self.events = InMemoryUpdateEventRepository()
        self.writer = KGEvolutionService(
            graph=self.graph, ledger=self.ledger, upstream=self.upstream, validations=self.validations,
            reviews=self.reviews, audit=self.audit, events=self.events, outbox=self.outbox, processed=self.processed,
            config=EvolutionPolicyConfig(stale_revision_policy=policy))
        self.reviewer = ReviewService(ledger=self.ledger, validations=self.validations, reviews=self.reviews,
                                      audit=self.audit, outbox=self.outbox)
        self.approve = approve
        items = json.loads((FIXTURES / "enrichment" / "batch_demo.json").read_text(encoding="utf-8"))["items"]
        self.batch = []
        for item in items:
            extraction = ExtractionResult.model_validate(item["extraction"])
            alignments = [AlignmentResult.model_validate(a) for a in item["alignments"]]
            self.upstream.add_extraction(extraction)
            for a in alignments:
                self.upstream.add_alignment(a)
            self.batch.append((extraction, alignments))

    def validator(self) -> ValidationService:
        return ValidationService(
            kg=self.graph.snapshot(), ledger=self.ledger, upstream=self.upstream, validations=self.validations,
            reviews=self.reviews, audit=self.audit, outbox=self.outbox, processed=self.processed,
            config=self.validation_config)

    def payloads(self, event_type: str) -> list[dict]:
        return [e["payload"] for e in self.outbox.events if e["event_type"] == event_type]

    def round(self) -> int:
        before = self.graph.revision
        enrichment = EnrichmentService(self.graph.snapshot(), self.ledger, self.outbox, config=self.enrichment_config)
        for extraction, alignments in self.batch:
            enrichment.propose(extraction, alignments)
        validator = self.validator()
        for event in self.payloads("proposal.created"):
            validator.handle_proposal_created(event)
        if self.approve:
            for task in self.reviewer.queue():
                if task.kind is ReviewTaskKind.PRE_APPLY:
                    self.reviewer.decide(task.review_task_id, reviewer_id="dr_demo", role=ActorRole.CLINICAL_REVIEWER,
                                         decision=ReviewDecision.APPROVE, reason="demo approval")
        while True:
            results = [r for r in map(self.writer.handle_proposal_accepted, self.payloads("proposal.accepted")) if r]
            conflicts = [c for c in self.payloads("kg.apply.conflict")
                         if self.processed.mark_processed("test.conflicts", c["event_id"])]
            if conflicts:
                validator = self.validator()
                for c in conflicts:
                    validator.validate(c["proposal_id"], reason="apply.409")
            # Dependency order (paper §2): an applied CREATE wakes the proposals blocked on it.
            woken = []
            applied = [a for a in self.payloads("kg.update.applied")
                       if self.processed.mark_processed("test.update_applied", a["event_id"])]
            if applied:
                validator = self.validator()
                for a in applied:
                    woken += validator.handle_update_applied(a)
                if self.approve:
                    self._approve_all()
            if not results and not conflicts and not woken:
                return self.graph.revision - before

    def _approve_all(self) -> None:
        for task in self.reviewer.queue():
            if task.kind is ReviewTaskKind.PRE_APPLY:
                self.reviewer.decide(task.review_task_id, reviewer_id="dr_demo", role=ActorRole.CLINICAL_REVIEWER,
                                     decision=ReviewDecision.APPROVE, reason="demo approval")

    def run(self, repeat: int = 1) -> None:
        for _ in range(repeat):
            for _ in range(5):
                if self.round() == 0:
                    break


def test_e2e04_three_runs_give_one_accepted_graph_and_no_duplicate_events():
    demo = Demo()
    demo.run()
    graph_after_first = demo.graph.to_fixture()
    events_after_first = [e["payload"]["event_id"] for e in demo.outbox.events]
    demo.run(repeat=2)
    assert demo.graph.to_fixture() == graph_after_first
    assert [e["payload"]["event_id"] for e in demo.outbox.events] == events_after_first
    assert len({e.update_event_id for e in demo.events.all()}) == len(demo.events) == 10
    applied = Counter(e.action for e in demo.events.of_kind(UpdateKind.APPLY))
    # LINK_RELATION: 'sốt cao' NARROWER Fever (paper §2 typed relation), applied after its CREATE.
    assert applied == {"ENRICH_LEXICAL": 3, "ENRICH_DESCRIPTION": 2, "ENRICH_CLAIM": 2, "ATTACH_EVIDENCE": 1,
                       "CREATE_PROVISIONAL": 1, "LINK_RELATION": 1}
    # One update event per applied proposal, one kg.update.applied per revision.
    assert demo.graph.revision == 45 + len(demo.events) and len(demo.payloads("kg.update.applied")) == len(demo.events)


def test_strict_and_rebasing_concurrency_policies_reach_the_same_accepted_graph():
    strict, rebase = Demo(policy=StaleRevisionPolicy.STRICT), Demo()
    strict.run()
    rebase.run()
    assert strict.graph.to_fixture() == rebase.graph.to_fixture()
    assert strict.payloads("kg.apply.conflict") and not rebase.payloads("kg.apply.conflict")


def test_e2e01_and_e2e02_new_vietnamese_description_and_ambiguous_term():
    demo = Demo()
    demo.run()
    snapshot = demo.graph.snapshot()
    assert snapshot.find_descriptions(DENGUE, "vi")
    mesh_nodes = [p for (label, _), p in demo.graph.state.nodes.items() if label == NodeLabel.MESH_RECORD]
    assert all(p["origin"] == "NLM" and set(p) <= {"mesh_uri", "mesh_snapshot_id", "active", "origin", "record_status",
                                                    "created_in_revision"} for p in mesh_nodes)
    ambiguous = next(p for p in demo.ledger.all() if p.action is UpdateAction.HUMAN_REVIEW)
    assert demo.events.apply_event_for(ambiguous.proposal_id) is None
    # 'sốt siêu vi' became neither a term of a MeSH record nor anything else in the accepted graph.
    assert not snapshot.find_lexical_terms("sốt siêu vi", "vi")


def test_e2e03_without_a_reviewer_claims_and_provisional_concepts_stay_out_of_the_graph():
    demo = Demo(approve=False)
    demo.run()
    applied = {e.action for e in demo.events.of_kind(UpdateKind.APPLY)}
    assert applied == {"ENRICH_LEXICAL", "ENRICH_DESCRIPTION", "ATTACH_EVIDENCE"}
    claims = {p.subject_ref.id: p.status for p in demo.ledger.all() if p.action is UpdateAction.ENRICH_CLAIM}
    # zh claim waits for a reviewer; the vi claim references the unapproved provisional 'sốt cao' and
    # stays blocked (paper §2: deferral blocks only dependent proposals) — never rejected, never applied.
    assert claims == {"claim_101": ProposalStatus.PENDING_REVIEW, "claim_001": ProposalStatus.READY_FOR_VALIDATION}


def test_e2e05_after_a_source_correction_both_graph_snapshots_and_their_evidence_remain():
    demo = Demo()
    demo.run()
    removed_version = "dv_vi_001"
    revision_before = demo.graph.revision
    demo.upstream.set_version_status(removed_version, "SOURCE_REMOVED")
    demo.validator().on_document_event({"event_type": "document.source_removed", "event_id": "evt_demo_removed",
                                        "document_version_id": removed_version})
    marks = [demo.writer.handle_revalidation_requested(e) for e in demo.payloads("kg.revalidation.requested")]
    assert marks and all(m.update_event is not None for m in marks)
    assert demo.graph.revision == revision_before + len(marks)

    queries = GraphQueries(demo.graph, demo.events)
    before, after = demo.graph.snapshot(revision_before), demo.graph.snapshot()
    assert len(before.all_lexical_terms()) >= len(after.all_lexical_terms())
    for mark in marks:
        applied = demo.events.apply_event_for(mark.proposal_id)
        assert applied is not None and mark.update_event.trigger_event_id == "evt_demo_removed"
        target = applied.target_ref_after
        if target is not None and target.kind in (RefKind.DESCRIPTION, RefKind.MEDICAL_CLAIM, RefKind.LEXICAL_TERM):
            # The evidence that led to the change is still traceable at both revisions.
            assert queries.evidence_of(target, revision=revision_before)
            assert queries.evidence_of(target)
