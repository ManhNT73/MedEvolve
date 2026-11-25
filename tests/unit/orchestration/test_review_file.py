"""Reviewers between cycles through a JSON decision file, on the demo stream (3 cycles; without
auto-accept every KG change of cycle 1 goes to review; cycle 2 raises 3 tasks that depend on the
CREATE_PROVISIONAL "sốt cao" of cycle 1)."""

import json
from pathlib import Path

import pytest

from medevolve.domain.enums import ActorRole, ProposalStatus, UpdateAction
from medevolve.evaluation import ReviewFile, ReviewFileError, Variant, experiment_identity, run_experiment
from medevolve.orchestration import approve_all
from medevolve.orchestration.clock import LogicalClock
from medevolve.orchestration.stream import load_stream
from medevolve.validation import load_validation_config

ROOT = Path(__file__).resolve().parents[3]
STREAM = ROOT / "tests" / "fixtures" / "cycles" / "stream_demo.json"
KG_PATH = ROOT / "tests" / "fixtures" / "enrichment" / "kg_snapshot.json"
KG = json.loads(KG_PATH.read_text(encoding="utf-8"))
CONFIG = load_validation_config(ROOT / "configs" / "validation_policy.yaml")


def identity(variant=Variant.FULL):
    return experiment_identity(variant=variant.value, stream_path=STREAM, kg_path=KG_PATH, n_cycles=None,
                               validation_config=CONFIG)


def run(path, variant=Variant.FULL):
    review_file = ReviewFile.open(path, identity(variant))
    try:
        return run_experiment(load_stream(STREAM), KG, variant, validation_config=CONFIG, review_file=review_file)
    finally:
        review_file.save()


def tasks(path):
    return json.loads(path.read_text(encoding="utf-8"))["tasks"]


def fill(path, choose=lambda entry: "APPROVE"):
    data = json.loads(path.read_text(encoding="utf-8"))
    for entry in data["tasks"]:
        if entry["decision"] is None:
            entry.update(decision=choose(entry), reviewer="annotator_1", reason="checked against the cited evidence")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def run_to_end(path, choose=lambda entry: "APPROVE"):
    for _ in range(5):
        result = run(path)
        if result.awaiting_review_after_cycle is None:
            return result
        fill(path, choose)
    raise AssertionError("did not finish")


def test_first_run_stops_after_cycle_1_and_exports_the_tasks_with_their_evidence(tmp_path):
    result = run(tmp_path / "full.json")
    assert result.awaiting_review_after_cycle == 1 and len(result.runner.reports) == 1
    exported = tasks(tmp_path / "full.json")
    assert len(exported) == 9 and {e["cycle"] for e in exported} == {1}
    assert all(e["decision"] is None and e["reviewer"] is None for e in exported)
    claim = next(e for e in exported if e["action"] == "ENRICH_CLAIM")
    assert claim["statement"].startswith("Dengue (") and " HAS_SYMPTOM Fever (" in claim["statement"]
    assert claim["evidence"][0]["quote"] == "患者常见症状包括发热。" and "⟦患者常见症状包括发热。⟧" in claim["evidence"][0]["context"]
    assert claim["document"]["language"] == "zh" and "JUDGE_ABSTAIN" in claim["review_reasons"]
    # Running again without decisions changes nothing.
    before = (tmp_path / "full.json").read_text(encoding="utf-8")
    assert run(tmp_path / "full.json").awaiting_review_after_cycle == 1
    assert (tmp_path / "full.json").read_text(encoding="utf-8") == before


def test_approving_every_task_through_the_file_matches_the_approve_all_policy(tmp_path):
    result = run_to_end(tmp_path / "full.json")
    reference = run_experiment(load_stream(STREAM), KG, Variant.FULL, validation_config=CONFIG, review=approve_all)
    assert result.runner.graph.to_fixture() == reference.runner.graph.to_fixture()
    strip = lambda m: {k: v for k, v in m.items() if k != "review_tasks"}  # noqa: E731
    assert strip(result.metrics) == strip(reference.metrics)
    assert [p.replay for p in result.review_points] == ["VERIFIED", "VERIFIED", "NEW"]
    # Tasks raised in the last cycle are not reviewed: they stay pending and count as not accepted.
    assert result.review_points[-1].reviewed is False and result.review_points[-1].open_after == 2
    assert result.metrics["review_tasks"] == {"raised": 14, "approved": 12, "rejected": 0, "open": 2, "superseded": 0}
    # Every decision is a human decision in the audit log, with the reviewer of the file.
    human = [a for a in result.runner.audit.entries if a.actor_role is ActorRole.CLINICAL_REVIEWER]
    assert len(human) == 12 and {(a.actor_id, a.to_status) for a in human} == {("annotator_1", ProposalStatus.APPROVED_BY_HUMAN)}


def test_deferred_task_stays_pending_blocks_its_dependents_and_is_not_asked_again(tmp_path):
    path = tmp_path / "full.json"
    run(path)
    create = lambda e: "DEFER" if e["action"] == UpdateAction.CREATE_PROVISIONAL.value else "APPROVE"  # noqa: E731
    result = run_to_end(path, create)
    deferred = next(e for e in tasks(path) if e["action"] == "CREATE_PROVISIONAL")
    proposal = result.runner.ledger.get(deferred["proposal_id"])
    # Pending until cycle 3, where its source version is superseded (temporal revalidation); never accepted.
    statuses = [a.to_status for a in result.runner.audit.for_proposal(proposal.proposal_id)]
    assert statuses == [ProposalStatus.PENDING_REVIEW, ProposalStatus.NEEDS_MORE_EVIDENCE]
    assert all(e["cycle"] == 1 for e in tasks(path))  # no cycle-2 task: its dependents stay blocked
    dependents = result.runner.ledger.find_dependents(proposal.proposal_id)
    assert dependents and all(d.status is ProposalStatus.READY_FOR_VALIDATION for d in dependents)
    assert result.metrics["N_con"] == 0


def test_rejected_task_moves_the_proposal_to_rejected_by_human(tmp_path):
    path = tmp_path / "full.json"
    run(path)
    result = run_to_end(path, lambda e: "REJECT" if e["action"] == "ENRICH_CLAIM" else "APPROVE")
    claim = next(e for e in tasks(path) if e["action"] == "ENRICH_CLAIM" and e["cycle"] == 1)
    assert result.runner.ledger.get(claim["proposal_id"]).status is ProposalStatus.REJECTED_BY_HUMAN


def test_the_file_is_bound_to_one_experiment(tmp_path):
    path = tmp_path / "full.json"
    run(path)
    with pytest.raises(ReviewFileError) as exc:
        ReviewFile.open(path, identity(Variant.WO_ALIGNMENT))
    assert exc.value.code == "EXPERIMENT_MISMATCH" and "variant" in str(exc.value)


@pytest.mark.parametrize("entry, message", [
    ({"decision": "APPROVE", "reviewer": "a", "reason": ""}, "non-empty reason"),
    ({"decision": "ACCEPT", "reviewer": "a", "reason": "x"}, "decision must be one of"),
    ({"decision": "APPROVE", "reason": "x"}, "non-empty reviewer"),
])
def test_invalid_entries_are_refused(tmp_path, entry, message):
    path = tmp_path / "full.json"
    run(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["tasks"][0].update({"reviewer": None, **entry})
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ReviewFileError, match=message):
        ReviewFile.open(path, identity())


def test_a_replay_that_does_not_reproduce_the_recorded_state_is_refused(tmp_path):
    path = tmp_path / "full.json"
    run(path)
    fill(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["replay"][0]["digest"] = "0" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ReviewFileError) as exc:
        run(path)
    assert exc.value.code == "REPLAY_DIVERGED" and "cycle 1" in str(exc.value)


def test_a_decision_for_a_task_the_replay_does_not_raise_is_refused(tmp_path):
    path = tmp_path / "full.json"
    run(path)
    fill(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["tasks"].append({**data["tasks"][0], "review_task_id": "00000000-0000-5000-8000-000000000000"})
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ReviewFileError) as exc:
        run(path)
    assert exc.value.code == "REPLAY_DIVERGED" and "raised no such task" in str(exc.value)


def test_changing_an_earlier_decision_recomputes_later_cycles_and_orphans_their_decisions(tmp_path):
    path = tmp_path / "full.json"
    run_to_end(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    create = next(e for e in data["tasks"] if e["action"] == "CREATE_PROVISIONAL")
    create.update(decision="REJECT", reason="not a distinct concept")
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    result = run(path)
    assert [p.replay for p in result.review_points] == ["VERIFIED", "RECOMPUTED"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    # The 3 cycle-2 decisions were about dependents of the rejected concept: kept, but orphaned.
    assert sorted(o["action"] for o in saved["orphaned"]) == ["ENRICH_CLAIM", "ENRICH_DESCRIPTION", "LINK_RELATION"]
    assert all(o["orphaned_at_cycle"] == 2 for o in saved["orphaned"])
    # Cycle 2 now raises a new task (the next record proposes the concept again): asked, not guessed.
    (new,) = [e for e in saved["tasks"] if e["decision"] is None]
    assert result.awaiting_review_after_cycle == 2 and new["cycle"] == 2 and new["action"] == "CREATE_PROVISIONAL"
    fill(path)
    assert run(path).awaiting_review_after_cycle is None
    assert [p.replay for p in run(path).review_points] == ["VERIFIED", "VERIFIED", "VERIFIED"]


def test_the_logical_clock_makes_every_stored_record_reproducible(tmp_path):
    first, second = run_to_end(tmp_path / "a.json"), run(tmp_path / "a.json")
    dump = lambda r: ([a.model_dump(mode="json") for a in r.runner.audit.entries],  # noqa: E731
                      [t.model_dump(mode="json") for t in r.runner.reviews.all()],
                      [v.model_dump(mode="json") for v in r.runner.validations.all()])
    assert dump(first) == dump(second)
    stamps = [a.at for a in first.runner.audit.entries]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
    # Pinned to the stream: cycle 1 starts at the latest acquisition time of its records.
    latest = max(r.acquired_at for r in load_stream(STREAM).cycles()[0])
    assert min(stamps) > latest.replace("Z", "+00:00")


def test_logical_clock_never_moves_back():
    clock = LogicalClock()
    clock.advance_to("2026-01-02T00:00:00Z")
    a = clock()
    clock.advance_to("2026-01-01T00:00:00Z")
    assert clock() > a and a.isoformat().startswith("2026-01-02T00:00:00.000001")


def test_policy_and_file_cannot_be_combined(tmp_path):
    with pytest.raises(ValueError):
        run_experiment(load_stream(STREAM), KG, Variant.FULL, validation_config=CONFIG, review=approve_all,
                       review_file=ReviewFile.open(tmp_path / "x.json", identity()))


def test_final_review_cycle_reviews_the_last_cycle_with_records_and_applies_it(tmp_path):
    """--review-cycle: one extra cycle without records; the last real cycle's tasks are exported."""
    path = tmp_path / "full.json"
    ident = experiment_identity(variant=Variant.FULL.value, stream_path=STREAM, kg_path=KG_PATH, n_cycles=1,
                                validation_config=CONFIG, final_review_cycle=True)
    assert ident["final_review_cycle"] is True and "final_review_cycle" not in identity()

    def once():
        review_file = ReviewFile.open(path, ident)
        try:
            return run_experiment(load_stream(STREAM), KG, Variant.FULL, validation_config=CONFIG, n_cycles=1,
                                  review_file=review_file, final_review_cycle=True)
        finally:
            review_file.save()

    first = once()
    assert first.awaiting_review_after_cycle == 1 and tasks(path)  # the only real cycle is reviewed
    fill(path)
    done = once()
    assert done.awaiting_review_after_cycle is None and len(done.runner.reports) == 2
    assert done.runner.reports[1].batch == [] and done.runner.reports[1].accepted > 0
