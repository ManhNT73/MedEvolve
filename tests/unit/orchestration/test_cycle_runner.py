"""Cycle semantics of the paper (§2): sequential validation against M ∪ H_t^(j-1), dependency order,
graph versions (t, j), Δ+/Δ-, deferral and re-entry, invariants after every accepted action."""

import copy

import pytest
from builders import BASE_KG, DENGUE, FEVER, SOURCE_ID, ExtractionBuilder, alignment, auto_accept_config, make_source

from medevolve.domain.enums import ProposalStatus, ReviewDecision, UpdateAction
from medevolve.domain.evolution import NodeKey, NodeLabel, UpdateKind
from medevolve.evolution.invariants import GraphInvariantError
from medevolve.orchestration import AcquiredRecord, CycleRunner, approve_all
from medevolve.persistence.graph_memory import InMemoryGraphStore
from medevolve.persistence.memory import InMemoryUpstreamStore

S = ProposalStatus


class Lab:
    """A CycleRunner over the builder KG with Module 2/3 outputs supplied per record."""

    def __init__(self, **runner_kw):
        self.extractions, self.alignments, self.extracted = {}, {}, []
        upstream = InMemoryUpstreamStore()
        upstream.add_source(make_source())
        self.runner = CycleRunner(
            graph=InMemoryGraphStore.from_kg_fixture(copy.deepcopy(BASE_KG)), upstream=upstream,
            extractor=self._extract, aligner=lambda e, r, kg: self.alignments.get(e.extraction_run_id, []),
            validation_config=runner_kw.pop("validation_config", auto_accept_config()), **runner_kw)

    def _extract(self, record):
        self.extracted.append(record.record_id)
        return self.extractions.get(record.record_id)

    def doc(self, record_id, at, build, *, document_id=None, text=None):
        b = ExtractionBuilder(run_id=f"ext_{record_id}", doc_version=record_id, chunk=f"ch_{record_id}")
        aligns = build(b, record_id)
        extraction = b.build()
        self.extractions[record_id] = extraction
        self.alignments[extraction.extraction_run_id] = aligns
        return AcquiredRecord(record_id=record_id, document_id=document_id or f"doc_{record_id}", source_id=SOURCE_ID,
                              language="vi", acquired_at=at, text=text if text is not None else b.document_text())

    def proposal(self, action, record_id=None):
        found = [p for p in self.runner.ledger.all() if p.action is action
                 and (record_id is None or p.document_version_id == record_id)]
        assert len(found) == 1, found
        return self.runner.ledger.get(found[0].proposal_id)


def exact_dengue(b, rid):
    b.mention(f"m_{rid}", "Sốt xuất huyết Dengue")
    return [alignment(f"m_{rid}", "EXACT", DENGUE, run_id=f"a_{rid}")]


def nil_with_description(b, rid):
    b.mention(f"m_{rid}", "bệnh lạ")
    b.description(f"d_{rid}", f"m_{rid}", "Mô tả bệnh lạ cho fixture.")
    return [alignment(f"m_{rid}", "NIL", run_id=f"a_{rid}")]


def test_each_accepted_action_is_a_graph_version_with_its_statement_delta():
    lab = Lab()
    report = lab.runner.run_cycle([lab.doc("dv_1", "2026-01-01T00:00:00Z", exact_dengue)])
    [step] = report.steps
    assert step.outcome == "ACCEPTED" and step.graph_version == (1, 1) and report.accepted == 1
    assert step.delta == {"added": 2, "removed": 0}  # term node + DENOTES, one anchor each
    assert step.invariants_checked and report.invariant_checks == 1
    [event] = lab.runner.update_events.of_kind(UpdateKind.APPLY)
    assert (event.cycle_index, event.cycle_step) == (1, 1) and event.graph_revision_after == 46
    assert event.evidence_ids and event.validation_run_id == step.validation_run_id


def test_proposals_run_in_acquisition_order_of_their_earliest_supporting_record():
    lab = Lab()

    def fever(b, rid):
        b.mention(f"m_{rid}", "sốt", "SYMPTOM_OR_SIGN")
        return [alignment(f"m_{rid}", "EXACT", FEVER, run_id=f"a_{rid}")]

    late = lab.doc("dv_late", "2026-01-02T00:00:00Z", exact_dengue)
    early = lab.doc("dv_early", "2026-01-01T00:00:00Z", fever)
    report = lab.runner.run_cycle([late, early])
    by_version = {s.graph_version: lab.runner.ledger.get(s.proposal_id).document_version_id for s in report.steps}
    assert by_version == {(1, 1): "dv_early", (1, 2): "dv_late"}


def test_deferral_blocks_only_dependents_which_reenter_after_review():
    lab = Lab()
    report = lab.runner.run_cycle([
        lab.doc("dv_1", "2026-01-01T00:00:00Z", nil_with_description),
        lab.doc("dv_2", "2026-01-01T01:00:00Z", exact_dengue),
    ])
    create = lab.proposal(UpdateAction.CREATE_PROVISIONAL)
    desc = lab.proposal(UpdateAction.ENRICH_DESCRIPTION)
    assert create.status is S.PENDING_REVIEW  # D5: provisional concepts are reviewed
    assert report.blocked == [desc.proposal_id] and desc.status is S.READY_FOR_VALIDATION
    assert {s.outcome for s in report.steps} == {"DEFERRED", "ACCEPTED"}  # the unrelated term went in

    lab.runner.review(approve_all, reviewer_id="dr_a")  # reviewers act between cycles
    report2 = lab.runner.run_cycle([])
    assert [(s.action, s.outcome, s.graph_version) for s in report2.steps] == [
        ("CREATE_PROVISIONAL", "ACCEPTED", (2, 1)),
        ("ENRICH_DESCRIPTION", "ACCEPTED", (2, 2)),
    ]
    # Validated against the graph *after* (2, 1): the concept it references exists by then.
    run = lab.runner.validations.latest_for(desc.proposal_id)
    assert run.kg_revision_validated == lab.runner.update_events.apply_event_for(create.proposal_id).graph_revision_after


def test_rejected_dependency_makes_its_dependents_fail_v3():
    lab = Lab()
    lab.runner.run_cycle([lab.doc("dv_1", "2026-01-01T00:00:00Z", nil_with_description)])
    lab.runner.review(lambda task, p: (ReviewDecision.REJECT, "not a concept"), reviewer_id="dr_a")
    report = lab.runner.run_cycle([])
    [step] = report.steps
    assert step.action == "ENRICH_DESCRIPTION" and step.outcome == "REJECTED"
    assert "DEPENDENCY_REJECTED" in step.codes


def test_duplicates_are_logged_not_extracted_and_bad_anchors_are_refused():
    lab = Lab()
    first = lab.doc("dv_1", "2026-01-01T00:00:00Z", exact_dengue)
    copy_ = AcquiredRecord(record_id="dv_copy", document_id="doc_copy", source_id=SOURCE_ID, language="vi",
                           acquired_at="2026-01-03T00:00:00Z", text=first.text)
    lab.runner.run_cycle([first])
    shifted = lab.doc("dv_bad", "2026-01-03T01:00:00Z", exact_dengue, text="X" + "context for Sốt xuất huyết Dengue")
    report = lab.runner.run_cycle([copy_, shifted])
    assert report.duplicates == [{"record_id": "dv_copy", "copy_of": "dv_1", "reason": "SEEN_IN_EARLIER_CYCLE",
                                  "source_id": SOURCE_ID}]
    assert lab.extracted == ["dv_1", "dv_bad"]  # the copy was never extracted
    assert any(p.startswith("ANCHOR_QUOTE_MISMATCH") for p in report.refused_extractions["dv_bad"])
    assert report.new_proposals == 0


def test_revision_supersedes_the_old_version_and_flags_what_rests_on_it():
    lab = Lab()
    lab.runner.run_cycle([lab.doc("dv_1", "2026-01-01T00:00:00Z", exact_dengue, document_id="doc_a")])
    term = lab.proposal(UpdateAction.ENRICH_LEXICAL)
    assert term.status is S.APPLIED

    def revised(b, rid):
        b.mention(f"m_{rid}", "Sốt xuất huyết Dengue", context="Bản sửa: Sốt xuất huyết Dengue")
        return [alignment(f"m_{rid}", "EXACT", DENGUE, run_id=f"a_{rid}")]

    report = lab.runner.run_cycle([lab.doc("dv_1b", "2026-01-08T00:00:00Z", revised, document_id="doc_a")])
    assert report.superseded == [("dv_1", "dv_1b")] and report.temporal_marks
    assert lab.runner.upstream.get_document_version("dv_1").status == "SUPERSEDED"
    term_id = lab.runner.update_events.apply_event_for(term.proposal_id).target_ref_after.id
    node = lab.runner.graph.state.node(NodeKey(label=NodeLabel.LEXICAL_TERM, id=term_id))
    # Flagged, never deleted; the new version's anchor is attached, but re-activation is a revalidation
    # decision, not a side effect of new evidence.
    assert node["record_status"] == "NEEDS_REVALIDATION"
    assert [s.action for s in report.steps] == ["ATTACH_EVIDENCE"] and report.steps[0].outcome == "ACCEPTED"
    assert any(e.startswith("ev_m_dv_1b") for e in node["evidence_ids"])


def test_an_invariant_violation_stops_the_run():
    lab = Lab()
    # Simulate an implementation bug that edits an official MeSH record outside the MeSH import job.
    # Official properties are read-only (an in-place edit fails at once); a bug can only replace the entry.
    nodes = lab.runner.graph.state.nodes
    with pytest.raises(TypeError):
        nodes[("MeSHRecord", DENGUE)]["active"] = False
    nodes[("MeSHRecord", DENGUE)] = {**nodes[("MeSHRecord", DENGUE)], "active": False}
    with pytest.raises(GraphInvariantError) as err:
        lab.runner.run_cycle([lab.doc("dv_1", "2026-01-01T00:00:00Z", lambda b, rid: (
            b.mention(f"m_{rid}", "sốt", "SYMPTOM_OR_SIGN"), [alignment(f"m_{rid}", "EXACT", FEVER, run_id="a1")])[1])])
    assert {v.code for v in err.value.violations} == {"MESH_MUTATED"}
