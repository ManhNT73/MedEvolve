"""Idempotency, replay and snapshot guards (§3.3 invariant, §11.4, §13.2, E2E-04)."""

import pytest
from builders import DENGUE, FEVER, ExtractionBuilder, Harness, alignment, kg_snapshot, one

from medevolve.domain.enums import ProposalStatus, ReasonCode, UpdateAction
from medevolve.domain.errors import ContractViolation, StaleSnapshotError


def _doc():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt cao", entity_type="SIGN_OR_SYMPTOM")
    ext.mention("m3", "sốt siêu vi")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2")
    alignments = [
        alignment("m1", "EXACT", DENGUE),
        alignment("m2", "NARROWER", FEVER),
        alignment("m3", "AMBIGUOUS", None, candidates=[
            {"target_uri": DENGUE, "retrieval_score": 0.8, "semantic_relation": "RELATED", "method": "embedding"}
        ]),
    ]
    return ext.build(), alignments


def test_running_same_input_three_times_creates_no_duplicates():
    """E2E-04 at Module 4 level: same proposals, same IDs, one event each."""
    extraction, alignments = _doc()
    h = Harness()
    first = h.run(extraction, alignments)
    ledger_size, events = len(h.ledger), len(h.outbox.events)
    assert ledger_size == len(first.new_proposals) > 0
    assert events == ledger_size

    for _ in range(2):
        again = h.run(extraction, alignments)
        assert again.new_proposals == []
        assert {p.proposal_id for p in again.replayed_proposals} == {p.proposal_id for p in first.new_proposals}
    assert len(h.ledger) == ledger_size
    assert len(h.outbox.events) == events


def test_replay_does_not_redecide_even_if_policy_outcome_would_change_status():
    extraction, alignments = _doc()
    h = Harness()
    first = h.run(extraction, alignments)
    # Module 5 rejects one proposal; replay must still return the recorded decision.
    target = one(first, UpdateAction.ENRICH_LEXICAL)
    h.ledger.set_status(target.proposal_id, ProposalStatus.REJECTED)
    again = h.run(extraction, alignments)
    assert again.new_proposals == []


def test_ids_independent_of_input_ordering():
    extraction, alignments = _doc()
    a = Harness().run(extraction, alignments)
    b = Harness().run(extraction, list(reversed(alignments)))
    assert sorted(p.idempotency_key for p in a.proposals) == sorted(p.idempotency_key for p in b.proposals)


def test_pending_duplicate_from_another_document_becomes_no_op():
    h = Harness()
    doc1 = ExtractionBuilder(run_id="ext_A", doc_version="dv_A")
    doc1.mention("m1", "Sốt Dengue")
    first = h.run(doc1.build(), [alignment("m1", "EXACT", DENGUE, run_id="al_A")])
    original = one(first, UpdateAction.ENRICH_LEXICAL)

    doc2 = ExtractionBuilder(run_id="ext_B", doc_version="dv_B")
    doc2.mention("m9", "sốt dengue")
    second = h.run(doc2.build(), [alignment("m9", "EXACT", DENGUE, run_id="al_B")])
    dup = one(second, UpdateAction.NO_OP)
    assert dup.payload["duplicate_of_proposal_id"] == original.proposal_id
    assert ReasonCode.DUPLICATE_OF_PENDING_PROPOSAL in dup.decision_trace.reason_codes


def test_rejected_duplicate_does_not_block_new_evidence():
    h = Harness()
    doc1 = ExtractionBuilder(run_id="ext_A", doc_version="dv_A")
    doc1.mention("m1", "Sốt Dengue")
    original = one(h.run(doc1.build(), [alignment("m1", "EXACT", DENGUE, run_id="al_A")]), UpdateAction.ENRICH_LEXICAL)
    h.ledger.set_status(original.proposal_id, ProposalStatus.REJECTED)

    doc2 = ExtractionBuilder(run_id="ext_B", doc_version="dv_B")
    doc2.mention("m9", "sốt dengue")
    retry = one(h.run(doc2.build(), [alignment("m9", "EXACT", DENGUE, run_id="al_B")]), UpdateAction.ENRICH_LEXICAL)
    assert retry.proposal_id != original.proposal_id


def test_mesh_snapshot_mismatch_requires_realignment():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE, mesh_snapshot_id="mesh-older")])
    p = one(result, UpdateAction.VERIFY_MORE)
    assert ReasonCode.ALIGNMENT_MESH_SNAPSHOT_MISMATCH in p.decision_trace.reason_codes


def test_alignment_newer_than_snapshot_is_refused():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    with pytest.raises(StaleSnapshotError):
        Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE, kg_revision=99)])


def test_alignment_for_unknown_or_duplicate_mention_is_contract_violation():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    extraction = ext.build()
    with pytest.raises(ContractViolation):
        Harness().run(extraction, [alignment("m_other", "EXACT", DENGUE)])
    with pytest.raises(ContractViolation):
        Harness().run(extraction, [alignment("m1", "EXACT", DENGUE), alignment("m1", "NIL", run_id="x")])


def test_missing_alignment_leaves_items_pending_without_proposals():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    result = Harness().run(ext.build(), [])
    assert result.proposals == []
    assert {(i.item_kind, i.reason) for i in result.pending_items} == {
        ("MENTION", "ALIGNMENT_MISSING"),
        ("DESCRIPTION", "SUBJECT_MENTION_NOT_ALIGNED"),
    }


def test_every_proposal_records_snapshot_and_policy_metadata():
    extraction, alignments = _doc()
    kg = kg_snapshot(revision=50)
    for p in Harness(kg).run(extraction, alignments).proposals:
        assert p.kg_revision_at_decision == 50
        assert p.mesh_snapshot_id == "mesh-test-snapshot"
        assert p.model_metadata.policy_version == "enrichment-policy-v1"
        assert p.decision_trace.rule_id
