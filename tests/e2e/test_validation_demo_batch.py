"""Modules 4 -> 5 on the demo batch (vi + zh) with the stand-in upstream records (§18.3 E2E-01..04)."""

import json
from collections import Counter
from pathlib import Path

from medevolve.domain.enums import ActorRole, ProposalStatus, ReviewDecision, UpdateAction
from medevolve.domain.policies import FORBIDDEN_OFFICIAL_FIELDS
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment import EnrichmentService, load_policy_config
from medevolve.persistence.memory import (
    InMemoryAuditLog,
    InMemoryKGSnapshot,
    InMemoryOutbox,
    InMemoryProcessedEvents,
    InMemoryProposalLedger,
    InMemoryReviewRepository,
    InMemoryUpstreamStore,
    InMemoryValidationRepository,
)
from medevolve.validation import ReviewService, ValidationPolicyConfig, ValidationService, load_validation_config

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"


class Demo:
    def __init__(self, *, auto_accept: bool):
        config = load_validation_config(ROOT / "configs" / "validation_policy.yaml")
        if auto_accept:
            config = ValidationPolicyConfig.model_validate(
                {**config.model_dump(mode="json"), "enable_auto_accept": True,
                 "auto_accept_trust_tiers": ["TIER_DEMO_TRUSTED"]}
            )
        self.kg = InMemoryKGSnapshot.from_json_file(FIXTURES / "enrichment" / "kg_snapshot.json")
        self.upstream = InMemoryUpstreamStore.from_json_file(FIXTURES / "validation" / "upstream_demo.json")
        self.ledger, self.outbox = InMemoryProposalLedger(), InMemoryOutbox()
        self.validations, self.reviews, self.audit = (
            InMemoryValidationRepository(), InMemoryReviewRepository(), InMemoryAuditLog())
        self.enrichment = EnrichmentService(self.kg, self.ledger, self.outbox,
                                            config=load_policy_config(ROOT / "configs" / "enrichment_policy.yaml"))
        self.validator = ValidationService(
            kg=self.kg, ledger=self.ledger, upstream=self.upstream, validations=self.validations,
            reviews=self.reviews, audit=self.audit, outbox=self.outbox, processed=InMemoryProcessedEvents(),
            config=config,
        )
        self.reviewer = ReviewService(ledger=self.ledger, validations=self.validations, reviews=self.reviews,
                                      audit=self.audit, outbox=self.outbox)
        items = json.loads((FIXTURES / "enrichment" / "batch_demo.json").read_text(encoding="utf-8"))["items"]
        self.batch = []
        for item in items:
            extraction = ExtractionResult.model_validate(item["extraction"])
            alignments = [AlignmentResult.model_validate(a) for a in item["alignments"]]
            self.upstream.add_extraction(extraction)
            for a in alignments:
                self.upstream.add_alignment(a)
            self.batch.append((extraction, alignments))

    def run(self, repeat: int = 1) -> None:
        for _ in range(repeat):
            for extraction, alignments in self.batch:
                self.enrichment.propose(extraction, alignments)
            for event in [e["payload"] for e in self.outbox.events if e["event_type"] == "proposal.created"]:
                self.validator.handle_proposal_created(event)

    def events(self, event_type: str) -> list[dict]:
        return [e["payload"] for e in self.outbox.events if e["event_type"] == event_type]

    def by(self, action: UpdateAction, subject_id: str):
        return next(p for p in self.ledger.all() if p.action is action and p.subject_ref.id == subject_id)


def test_demo_batch_validation_outcomes_and_idempotency():
    demo = Demo(auto_accept=True)
    demo.run(repeat=3)  # E2E-04: three runs, one outcome
    statuses = Counter((p.action.value, p.status.value) for p in demo.ledger.all())
    assert statuses == {
        ("ENRICH_LEXICAL", "ACCEPTED"): 3,
        ("ATTACH_EVIDENCE", "ACCEPTED"): 1,
        ("ENRICH_DESCRIPTION", "ACCEPTED"): 2,       # verbatim evidence, exact mapping
        ("CREATE_PROVISIONAL", "PENDING_REVIEW"): 1,  # 'sốt cao' NARROWER: provisional + review (D5)
        ("HUMAN_REVIEW", "PENDING_REVIEW"): 1,        # 'sốt siêu vi' AMBIGUOUS
        ("ENRICH_CLAIM", "PENDING_REVIEW"): 1,        # zh claim: claims are never auto-accepted
        # Paper §2 dependency order: both reference the provisional 'sốt cao' introduced by the
        # pending CREATE, so they are blocked (not validated, not rejected) until it is applied.
        ("ENRICH_CLAIM", "READY_FOR_VALIDATION"): 1,   # vi claim Dengue HAS_SYMPTOM 'sốt cao'
        ("LINK_RELATION", "READY_FOR_VALIDATION"): 1,  # 'sốt cao' NARROWER Fever (typed relation)
    }
    assert len(demo.validations) == 9
    assert len(demo.events("proposal.accepted")) == 6
    assert len({e["payload"]["event_id"] for e in demo.outbox.events}) == len(demo.outbox.events)


def test_e2e01_vietnamese_description_attaches_to_mesh_record_without_touching_mesh():
    demo = Demo(auto_accept=True)
    demo.run()
    desc = demo.by(UpdateAction.ENRICH_DESCRIPTION, "desc_001")
    assert desc.status is ProposalStatus.ACCEPTED
    assert desc.target_ref.id == "mesh:PLACEHOLDER_DENGUE" and desc.payload["language"] == "vi"
    assert not FORBIDDEN_OFFICIAL_FIELDS & set(desc.payload)
    result = demo.validations.latest_for(desc.proposal_id)
    assert result.checks.evidence_grounded and result.judge.cited_evidence_ids == ["ev_001"]
    [event] = [e for e in demo.events("proposal.accepted") if e["proposal_id"] == desc.proposal_id]
    assert event["expected_kg_revision"] == 45 and event["mesh_snapshot_id"] == "mesh-2026-snapshot-A"


def test_e2e02_ambiguous_term_needs_review_and_never_becomes_exact():
    demo = Demo(auto_accept=True)
    demo.run()
    ambiguous = demo.by(UpdateAction.HUMAN_REVIEW, "m_004")
    assert ambiguous.status is ProposalStatus.PENDING_REVIEW
    assert not any(p.subject_ref.id == "m_004" and p.action in (UpdateAction.LINK, UpdateAction.ENRICH_LEXICAL)
                   for p in demo.ledger.all())
    accepted_ids = {e["proposal_id"] for e in demo.events("proposal.accepted")}
    assert ambiguous.proposal_id not in accepted_ids


def test_e2e03_claim_is_blocked_until_a_human_approves():
    demo = Demo(auto_accept=True)
    demo.run()
    claim = demo.by(UpdateAction.ENRICH_CLAIM, "claim_101")
    assert claim.status is ProposalStatus.PENDING_REVIEW
    assert claim.proposal_id not in {e["proposal_id"] for e in demo.events("proposal.accepted")}
    [task] = [t for t in demo.reviewer.queue() if t.proposal_id == claim.proposal_id]
    demo.reviewer.decide(task.review_task_id, reviewer_id="dr_demo", role=ActorRole.CLINICAL_REVIEWER,
                         decision=ReviewDecision.APPROVE, reason="Evidence states the symptom.")
    assert demo.ledger.get(claim.proposal_id).status is ProposalStatus.APPROVED_BY_HUMAN
    assert claim.proposal_id in {e["proposal_id"] for e in demo.events("proposal.accepted")}


def test_default_policy_accepts_nothing_without_review():
    """configs/validation_policy.yaml as shipped: auto-accept off, demo sources not trusted."""
    demo = Demo(auto_accept=False)
    demo.run()
    assert demo.events("proposal.accepted") == []
    assert {p.status for p in demo.ledger.all()} == {ProposalStatus.PENDING_REVIEW, ProposalStatus.READY_FOR_VALIDATION}
