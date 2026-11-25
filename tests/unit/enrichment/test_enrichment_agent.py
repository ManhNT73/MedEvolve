"""Module 4 LLM agent: concept identity before CREATE_PROVISIONAL (paper §2; spec §7.3, ablation A7).

The model is scripted (`ScriptedChat`): these tests check the loop, the guards and how a decision
becomes proposals — not the quality of a real model.
"""

from builders import (
    DENGUE,
    EvolutionPipeline,
    ExtractionBuilder,
    Harness,
    Pipeline,
    ScriptedChat,
    alignment,
    by_action,
    decide,
    enrichment_agent_config,
    kg_snapshot,
    one,
    tamper,
)

from medevolve.domain.enums import Language, ProposalStatus, ReasonCode, RefKind, ReviewFlag, UpdateAction, ValidationDecision
from medevolve.domain.evolution import ApplyOutcome
from medevolve.domain.refs import Ref
from medevolve.enrichment import EnrichmentPolicyConfig

HFMD = "MEDE:LC:hfmd-vi"
OTHER_SENSE = "MEDE:LC:other-sense"


def _kg_with_local(*concepts, terms=()):
    return kg_snapshot(local_concepts=list(concepts), lexical_terms=list(terms))


def _hfmd(**extra):
    return {"local_concept_id": HFMD, "preferred_label": "bệnh tay chân miệng", "language": "vi",
            "status": "ACCEPTED", "entity_type": "DISEASE_OR_SYNDROME", **extra}


SEARCH_VI = {"action": "SEARCH", "queries": [{"text": "bệnh tay chân miệng"}], "reason": "Vietnamese name"}


def _zh_doc(run_id="ext_zh", doc="dv_zh"):
    ext = ExtractionBuilder(run_id=run_id, language="zh", doc_version=doc)
    ext.mention("m1", "手足口病", context="手足口病是一种儿童常见传染病。")
    ext.description("d1", "m1", "手足口病是由肠道病毒引起的传染病。")
    return ext


def _vi_doc(run_id="ext_vi_tcm", doc="dv_vi_tcm"):
    ext = ExtractionBuilder(run_id=run_id, language="vi", doc_version=doc)
    ext.mention("m1", "bệnh TCM", context="bệnh TCM thường gặp ở trẻ nhỏ.")
    ext.description("d1", "m1", "bệnh TCM do virus đường ruột gây ra.")
    return ext


def test_same_language_synonym_is_added_as_a_term_of_the_existing_local_concept():
    chat = ScriptedChat(
        SEARCH_VI,
        decide("SAME_AS", "bệnh tay chân miệng", reason="TCM is the usual abbreviation of tay chân miệng."),
    )
    h = Harness(_kg_with_local(_hfmd()), enrichment_agent_config(), chat=chat)
    result = h.run(_vi_doc().build(), [alignment("m1", "NIL")])

    assert not by_action(result, UpdateAction.CREATE_PROVISIONAL)
    lexical = one(result, UpdateAction.ENRICH_LEXICAL)
    assert lexical.target_ref.id == HFMD
    assert lexical.payload["language"] == "vi" and lexical.payload["mapping_type"] == "SYNONYM"
    assert ReviewFlag.MODEL_ONLY_EQUIVALENCE in lexical.review_flags
    assert ReasonCode.AGENT_SAME_AS_LOCAL_CONCEPT in lexical.decision_trace.reason_codes
    assert lexical.depends_on == []
    trace = lexical.decision_trace.features["agent"]
    assert [s["action"] for s in trace["steps"]] == ["SEARCH", "DECIDE"]
    assert lexical.model_metadata.model_id == "test/enrichment-agent"
    assert lexical.model_metadata.prompt_version == "enrichment-agent-v2"
    # The description of the same mention now enriches that concept.
    assert one(result, UpdateAction.ENRICH_DESCRIPTION).target_ref.id == HFMD
    # Source text reached the model as data, the similarity score did not.
    first = chat.calls[0][1]["content"]
    assert "bệnh TCM thường gặp ở trẻ nhỏ." in first and "score" not in first


def test_zh_mention_is_never_compared_with_a_vi_local_concept():
    """local-layer-design.md §4: no VI<->ZH identity; a search in Vietnamese finds nothing for a zh mention."""
    chat = ScriptedChat(SEARCH_VI, decide("CREATE", reason="no Chinese local concept"))
    result = Harness(_kg_with_local(_hfmd()), enrichment_agent_config(), chat=chat).run(
        _zh_doc().build(), [alignment("m1", "NIL")])
    assert '"local_candidates": []' in chat.calls[0][1]["content"]
    assert "No new candidates." in chat.calls[1][-1]["content"]
    create = one(result, UpdateAction.CREATE_PROVISIONAL)
    assert create.payload["language"] == "zh" and not by_action(result, UpdateAction.ENRICH_LEXICAL)


def test_mention_can_join_a_concept_proposed_earlier_in_the_batch():
    chat = ScriptedChat(
        decide("CREATE", reason="no local concept"),
        {"action": "SEARCH", "queries": [{"text": "bệnh lạ X"}]},
        decide("SAME_AS", "bệnh lạ X", reason="same disease name with a classifier"),
    )
    h = Harness(kg_snapshot(), enrichment_agent_config(), chat=chat)
    vi = ExtractionBuilder(run_id="ext_vi", doc_version="dv_vi")
    vi.mention("m1", "bệnh lạ X", context="Ca bệnh lạ X lan nhanh.")
    vi2 = ExtractionBuilder(run_id="ext_vi2", doc_version="dv_vi2")
    vi2.mention("m1", "căn bệnh X", context="căn bệnh X lây rất nhanh.")
    vi2.description("d1", "m1", "căn bệnh X là một bệnh truyền nhiễm mới.")
    first, second = h.service().propose_batch([
        (vi.build(), [alignment("m1", "NIL", run_id="a_vi")]),
        (vi2.build(), [alignment("m1", "NIL", run_id="a_vi2")]),
    ])

    create = one(first, UpdateAction.CREATE_PROVISIONAL)
    assert ReasonCode.AGENT_NEW_CONCEPT in create.decision_trace.reason_codes
    lexical = one(second, UpdateAction.ENRICH_LEXICAL)
    concept = create.payload["proposed_local_concept_id"]
    assert lexical.target_ref.id == concept
    assert lexical.depends_on == [create.proposal_id]
    assert ReasonCode.REFERENCES_PROPOSED_CONCEPT in lexical.decision_trace.reason_codes
    description = one(second, UpdateAction.ENRICH_DESCRIPTION)
    assert description.target_ref.id == concept and description.depends_on == [create.proposal_id]
    # The pending concept was shown (first card or search observation) as a proposal, not a KG concept.
    shown = chat.calls[1][1]["content"] + chat.calls[2][-1]["content"]
    assert "PROPOSED:READY_FOR_VALIDATION" in shown


def test_agent_can_tell_a_same_label_concept_is_another_sense():
    # Rules alone: a local concept with the same label -> HUMAN_REVIEW. The agent decides CREATE.
    lookalike = {"local_concept_id": OTHER_SENSE, "preferred_label": "sốt siêu vi", "language": "vi",
                 "entity_type": "SYMPTOM_OR_SIGN"}
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi", context="Bệnh sốt siêu vi ở trẻ em.")
    rules = Harness(_kg_with_local(lookalike)).run(ext.build(), [alignment("m1", "NIL")])
    assert one(rules, UpdateAction.HUMAN_REVIEW)

    chat = ScriptedChat(decide("CREATE", reason="the local concept is a symptom, the mention a disease"))
    agentic = Harness(_kg_with_local(lookalike), enrichment_agent_config(), chat=chat).run(
        ext.build(), [alignment("m1", "NIL")])
    create = one(agentic, UpdateAction.CREATE_PROVISIONAL)
    assert create.decision_trace.features["agent_decision"] == "CREATE"
    assert "local_concepts_with_same_label" in chat.calls[0][1]["content"]


def test_review_decision_keeps_the_candidate_change_and_the_suspected_equivalent():
    chat = ScriptedChat(SEARCH_VI, decide("REVIEW", "bệnh tay chân miệng", reason="may be the same disease",
                               uncertainties=["context too short"]))
    result = Harness(_kg_with_local(_hfmd()), enrichment_agent_config(), chat=chat).run(
        _vi_doc().build(), [alignment("m1", "NIL")])
    review = one(result, UpdateAction.HUMAN_REVIEW)
    assert ReasonCode.AGENT_REQUESTED_REVIEW in review.decision_trace.reason_codes
    assert review.payload["existing_entity_ref"] == {"kind": "LOCAL_CONCEPT", "id": HFMD}
    assert review.payload["candidate_change"]["action"] == "CREATE_PROVISIONAL"
    assert review.decision_trace.features["agent_uncertainties"] == ["context too short"]
    # The mention has no concept yet: its description waits for the review.
    assert one(result, UpdateAction.VERIFY_MORE).depends_on == [review.proposal_id]


def test_same_as_across_entity_types_is_downgraded_to_review():
    pathogen = {"local_concept_id": "MEDE:LC:ev71", "preferred_label": "EV71", "language": "vi",
                "entity_type": "PATHOGEN"}
    ext = ExtractionBuilder()
    ext.mention("m1", "bệnh do EV71", context="Ca bệnh do EV71 nặng.")
    chat = ScriptedChat(decide("SAME_AS", "EV71"))
    result = Harness(_kg_with_local(pathogen), enrichment_agent_config(), chat=chat).run(
        ext.build(), [alignment("m1", "NIL")])
    review = one(result, UpdateAction.HUMAN_REVIEW)
    assert "AGENT_SAME_AS_TYPE_MISMATCH" in review.decision_trace.reason_codes
    assert not by_action(result, UpdateAction.ENRICH_LEXICAL)


def test_invented_candidate_id_gets_one_repair():
    chat = ScriptedChat(
        {"action": "DECIDE", "decision": "SAME_AS", "candidate_id": "l9", "reason": "x"},
        decide("CREATE"),
    )
    result = Harness(kg_snapshot(), enrichment_agent_config(), chat=chat).run(
        _zh_doc().build(), [alignment("m1", "NIL")])
    assert len(chat.calls) == 2
    assert '"UNKNOWN_CANDIDATE_ID"' in chat.calls[1][-1]["content"]
    create = one(result, UpdateAction.CREATE_PROVISIONAL)
    assert [s["action"] for s in create.decision_trace.features["agent"]["steps"]] == ["INVALID", "DECIDE"]


def test_mesh_or_unknown_concepts_cannot_be_chosen():
    # Only local candidates are shown; a MeSH URI in the reply is not a candidate id.
    chat = ScriptedChat(
        {"action": "DECIDE", "decision": "SAME_AS", "candidate_id": DENGUE},
        {"action": "DECIDE", "decision": "SAME_AS", "candidate_id": DENGUE},
        {"action": "DECIDE", "decision": "SAME_AS", "candidate_id": DENGUE},
    )
    result = Harness(kg_snapshot(), enrichment_agent_config(), chat=chat).run(
        _zh_doc().build(), [alignment("m1", "NIL")])
    create = one(result, UpdateAction.CREATE_PROVISIONAL)  # agent failed -> rule decision
    assert ReasonCode.AGENT_UNAVAILABLE in create.decision_trace.reason_codes
    assert create.decision_trace.features["agent_error"] == "AGENT_OUTPUT_INVALID:UNKNOWN_CANDIDATE_ID"


def test_provider_error_degrades_to_the_rule_decision():
    chat = ScriptedChat(RuntimeError("provider down"))
    result = Harness(kg_snapshot(), enrichment_agent_config(), chat=chat).run(
        _zh_doc().build(), [alignment("m1", "NIL")])
    create = one(result, UpdateAction.CREATE_PROVISIONAL)
    assert ReasonCode.AGENT_UNAVAILABLE in create.decision_trace.reason_codes
    assert create.decision_trace.features["agent_error"] == "AGENT_PROVIDER_ERROR:RuntimeError"


def test_on_failure_fail_leaves_the_mention_and_its_records_pending_until_the_next_run():
    h = Harness(kg_snapshot(), enrichment_agent_config(on_failure="FAIL"), chat=ScriptedChat(RuntimeError("down")))
    extraction = _zh_doc().build()
    first = h.run(extraction, [alignment("m1", "NIL")])
    assert first.proposals == []
    assert {(i.item_kind, i.reason) for i in first.pending_items} == {
        ("MENTION", "AGENT_FAILED:AGENT_PROVIDER_ERROR:RuntimeError"),
        ("DESCRIPTION", "SUBJECT_MENTION_NOT_ALIGNED"),
    }
    h.chat = ScriptedChat(decide("CREATE"))
    second = h.run(extraction, [alignment("m1", "NIL")])
    assert one(second, UpdateAction.CREATE_PROVISIONAL)
    assert one(second, UpdateAction.ENRICH_DESCRIPTION)


def test_replay_returns_stored_decisions_without_calling_the_model():
    chat = ScriptedChat(SEARCH_VI, decide("SAME_AS", "bệnh tay chân miệng"))
    h = Harness(_kg_with_local(_hfmd()), enrichment_agent_config(), chat=chat)
    extraction = _vi_doc().build()
    first = h.run(extraction, [alignment("m1", "NIL")])
    h.chat = ScriptedChat()  # no replies: any call fails the test
    second = h.run(extraction, [alignment("m1", "NIL")])
    assert second.new_proposals == []
    assert {p.proposal_id for p in second.replayed_proposals} == {p.proposal_id for p in first.proposals}
    # The replayed SAME_AS decision still resolves the description to the chosen concept.
    assert one(second, UpdateAction.ENRICH_DESCRIPTION).target_ref.id == HFMD


def test_identical_label_already_pending_is_a_duplicate_without_asking_the_agent():
    chat = ScriptedChat(decide("CREATE"))
    h = Harness(kg_snapshot(), enrichment_agent_config(), chat=chat)
    a = ExtractionBuilder(run_id="ext_1", doc_version="dv_1")
    a.mention("m1", "bệnh lạ", context="Một bệnh lạ.")
    b = ExtractionBuilder(run_id="ext_2", doc_version="dv_2")
    b.mention("m2", "Bệnh  lạ", context="Lại Bệnh  lạ.")
    first, second = h.service().propose_batch([
        (a.build(), [alignment("m1", "NIL", run_id="a1")]),
        (b.build(), [alignment("m2", "NIL", run_id="a2")]),
    ])
    assert len(chat.calls) == 1
    assert one(second, UpdateAction.NO_OP).payload["duplicate_of_proposal_id"] == one(
        first, UpdateAction.CREATE_PROVISIONAL).proposal_id


def test_budget_exhaustion_degrades_the_remaining_mentions():
    chat = ScriptedChat(decide("CREATE"))
    h = Harness(kg_snapshot(), enrichment_agent_config(max_model_calls_per_batch=1), chat=chat)
    ext = ExtractionBuilder()
    ext.mention("m1", "bệnh A", context="bệnh A")
    ext.mention("m2", "bệnh B", context="bệnh B")
    result = h.run(ext.build(), [alignment("m1", "NIL"), alignment("m2", "NIL")])
    creates = sorted(by_action(result, UpdateAction.CREATE_PROVISIONAL), key=lambda p: p.payload["preferred_label"])
    assert ReasonCode.AGENT_NEW_CONCEPT in creates[0].decision_trace.reason_codes
    assert creates[1].decision_trace.features["agent_error"] == "AGENT_BUDGET_EXHAUSTED"


def test_rule_and_agent_runs_never_share_proposal_ids():
    extraction = _zh_doc().build()
    rule = Harness(kg_snapshot()).run(extraction, [alignment("m1", "NIL")])
    agent = Harness(kg_snapshot(), enrichment_agent_config(), chat=ScriptedChat(decide("CREATE"))).run(
        extraction, [alignment("m1", "NIL")])
    assert one(rule, UpdateAction.CREATE_PROVISIONAL).proposal_id != one(agent, UpdateAction.CREATE_PROVISIONAL).proposal_id
    # Same concept identity either way (deterministic local concept id).
    assert one(rule, UpdateAction.CREATE_PROVISIONAL).payload["proposed_local_concept_id"] == one(
        agent, UpdateAction.CREATE_PROVISIONAL).payload["proposed_local_concept_id"]


def test_rule_only_config_dumps_as_before():
    assert "agent" not in EnrichmentPolicyConfig().model_dump(mode="json")
    assert "agent" in enrichment_agent_config().model_dump(mode="json")


def test_model_only_equivalence_is_always_reviewed_even_with_auto_accept():
    pl = Pipeline(_kg_with_local(_hfmd()), enrichment_config=enrichment_agent_config())
    lexical = _same_as_lexical(pl)
    out = pl.validator().validate(lexical.proposal_id)
    assert out.result.decision is ValidationDecision.PENDING_REVIEW
    assert "MANDATORY_REVIEW_MODEL_ONLY_EQUIVALENCE" in out.result.review_reasons


def _same_as_lexical(pl):
    pl.enrichment_chat = ScriptedChat(SEARCH_VI, decide("SAME_AS", "bệnh tay chân miệng"))
    ext = ExtractionBuilder(language="vi")
    ext.mention("m1", "bệnh TCM", context="bệnh TCM thường gặp ở trẻ nhỏ.")
    return one(pl.enrich(ext, [alignment("m1", "NIL")]), UpdateAction.ENRICH_LEXICAL)


def test_forged_agent_identity_is_still_rejected_by_validation():
    # The flag alone is not a basis: the trace must name the same local concept...
    pl = Pipeline(_kg_with_local(_hfmd()), enrichment_config=enrichment_agent_config())
    lexical = _same_as_lexical(pl)
    tamper(pl, lexical, decision_trace=lexical.decision_trace.model_copy(update={"features": {}}))
    out = pl.validator().validate(lexical.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED

    # ...and a MeSH target is never an agent identity, flag or not.
    pl = Pipeline(_kg_with_local(_hfmd()), enrichment_config=enrichment_agent_config())
    lexical = _same_as_lexical(pl)
    mesh = Ref(kind=RefKind.MESH_RECORD, id=DENGUE)
    features = {**lexical.decision_trace.features, "agent_concept": mesh.key()}
    tamper(pl, lexical, target_ref=mesh, decision_trace=lexical.decision_trace.model_copy(update={"features": features}))
    out = pl.validator().validate(lexical.proposal_id)
    assert out.result.decision is ValidationDecision.REJECTED


def test_e2e_vi_synonym_joins_a_vi_concept_created_in_the_same_cycle_and_zh_stays_separate():
    """Modules 4 -> 5 -> 6: CREATE (vi) is reviewed and applied; the dependent vi term is blocked until
    then, always reviewed (model-only identity) and lands on the same concept. A zh mention of the same
    disease never sees the vi concept: it becomes its own zh concept (local-layer-design.md §4)."""
    pl = EvolutionPipeline(enrichment_config=enrichment_agent_config())
    pl.enrichment_chat = ScriptedChat(
        decide("CREATE"),
        {"action": "SEARCH", "queries": [{"text": "bệnh lạ X"}]},
        decide("SAME_AS", "bệnh lạ X"),
        {"action": "SEARCH", "queries": [{"text": "bệnh lạ X"}]},
        decide("CREATE"),
    )
    vi = ExtractionBuilder(run_id="ext_vi", doc_version="dv_vi")
    vi.mention("m1", "bệnh lạ X", context="Ca bệnh lạ X lan nhanh.")
    vi2 = ExtractionBuilder(run_id="ext_vi2", doc_version="dv_vi2")
    vi2.mention("m1", "căn bệnh X", context="căn bệnh X lây rất nhanh.")
    zh = ExtractionBuilder(run_id="ext_zh", language="zh", doc_version="dv_zh")
    zh.mention("m1", "X怪病", context="X怪病传播很快。")
    create = one(pl.enrich(vi, [alignment("m1", "NIL", run_id="a_vi")]), UpdateAction.CREATE_PROVISIONAL)
    lexical = one(pl.enrich(vi2, [alignment("m1", "NIL", run_id="a_vi2")]), UpdateAction.ENRICH_LEXICAL)
    assert lexical.depends_on == [create.proposal_id]
    zh_create = one(pl.enrich(zh, [alignment("m1", "NIL", run_id="a_zh")]), UpdateAction.CREATE_PROVISIONAL)
    assert zh_create.payload["language"] == "zh"
    assert zh_create.payload["proposed_local_concept_id"] != create.payload["proposed_local_concept_id"]

    pl.validate_all()
    assert pl.status_of(create.proposal_id) is ProposalStatus.PENDING_REVIEW
    assert pl.status_of(lexical.proposal_id) is ProposalStatus.READY_FOR_VALIDATION  # blocked
    pl.approve(create.proposal_id)
    assert pl.apply(create.proposal_id).outcome is ApplyOutcome.APPLIED

    pl.refresh()
    [run] = [r for r in pl.validator().validate_ready() if r.result.proposal_id == lexical.proposal_id]
    assert run.result.decision is ValidationDecision.PENDING_REVIEW
    assert "MANDATORY_REVIEW_MODEL_ONLY_EQUIVALENCE" in run.result.review_reasons
    pl.approve(lexical.proposal_id, reason="căn bệnh X is bệnh lạ X.")
    assert pl.apply(lexical.proposal_id).outcome is ApplyOutcome.APPLIED

    concept = Ref(kind=RefKind.LOCAL_CONCEPT, id=create.payload["proposed_local_concept_id"])
    [term] = pl.refresh().find_lexical_terms("căn bệnh x", Language.VI)
    assert term.denotes == (concept,)
