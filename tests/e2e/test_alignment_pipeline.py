"""Module 3 output feeding Module 4 -> Module 5 (§18.3 E2E-01/E2E-02, Scenario B §14.2)."""

from builders import (
    MESH_SNAPSHOT,
    VI_DENGUE_ALIAS,
    AlignmentHarness,
    ExtractionBuilder,
    Pipeline,
    alignment_kg,
    alignment_mesh,
    by_action,
    one,
)

from medevolve.domain.enums import GateId, GateStatus, MappingType, ProposalStatus, ReviewFlag, UpdateAction

DENGUE = "mesh:PLACEHOLDER_DENGUE"


def setup(lexical_terms=()):
    mesh = alignment_mesh(MESH_SNAPSHOT)
    kg = alignment_kg(mesh, lexical_terms=lexical_terms)
    return mesh, kg, Pipeline(kg=kg), AlignmentHarness(mesh=mesh, kg=kg)


def align(harness, builder):
    batch = harness.service().align_document_extraction(builder.build(), document_text=builder.document_text())
    assert batch.complete
    return batch.results


def test_e2e01_vietnamese_description_attaches_to_existing_mesh_record():
    mesh, _, pipe, aligner = setup([VI_DENGUE_ALIAS])
    scope_before = mesh.get(DENGUE).scope_note
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt xuất huyết", context="Bệnh sốt xuất huyết do virus Dengue gây ra.")
    ext.description("d1", "m1", "Bệnh sốt xuất huyết do virus Dengue gây ra.", evidence_ids=["ev_m1"])
    alignments = align(aligner, ext)
    assert (alignments[0].mapping_type, alignments[0].selected_target_uri) == (MappingType.SYNONYM, DENGUE)

    result = pipe.enrich(ext, alignments)
    desc = one(result, UpdateAction.ENRICH_DESCRIPTION)
    assert desc.target_ref.id == DENGUE
    pipe.validate_all()
    assert pipe.status_of(desc.proposal_id) is ProposalStatus.ACCEPTED
    assert mesh.get(DENGUE).scope_note == scope_before  # official MeSH untouched


def test_e2e02_ambiguous_chinese_term_goes_to_review_not_exact():
    _, _, pipe, aligner = setup()
    ext = ExtractionBuilder(language="zh")
    ext.mention("m1", "病毒性发热", "SYMPTOM_OR_SIGN", context="病毒性发热多见于儿童。")
    alignments = align(aligner, ext)
    a = alignments[0]
    assert a.mapping_type is MappingType.AMBIGUOUS and a.selected_target_uri is None
    assert "mesh:PLACEHOLDER_FEVER" in {c.target_uri for c in a.candidates}

    result = pipe.enrich(ext, alignments)
    assert not by_action(result, UpdateAction.LINK) and not by_action(result, UpdateAction.ENRICH_LEXICAL)
    review = one(result, UpdateAction.HUMAN_REVIEW)
    pipe.validate_all()
    assert pipe.status_of(review.proposal_id) is ProposalStatus.PENDING_REVIEW


def test_scenario_b_lay_term_becomes_reviewed_provisional_candidate():
    _, _, pipe, aligner = setup([VI_DENGUE_ALIAS])
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt siêu vi", context="Trẻ bị sốt siêu vi thường sốt vài ngày.")
    alignments = align(aligner, ext)
    a = alignments[0]
    assert a.mapping_type is MappingType.NIL and a.selected_target_uri is None and a.requires_review

    result = pipe.enrich(ext, alignments)
    provisional = one(result, UpdateAction.CREATE_PROVISIONAL)
    assert ReviewFlag.UPSTREAM_REVIEW_REQUESTED in provisional.review_flags
    pipe.validate_all()
    assert pipe.status_of(provisional.proposal_id) is ProposalStatus.PENDING_REVIEW


def test_model_only_equivalence_reaches_module5_as_reviewed_lexical_enrichment():
    from builders import ScriptedChat, agent_config, candidate_id

    def decide(messages):
        cid = candidate_id(messages, "Dengue")
        return {"action": "DECIDE", "mapping_type": "SYNONYM", "selected_candidate_id": cid,
                "judgements": [{"candidate_id": cid, "relation": "SYNONYM", "certainty": "HIGH"}],
                "reason": "Vietnamese name of the disease in this context.", "uncertainties": []}

    mesh = alignment_mesh(MESH_SNAPSHOT)
    kg = alignment_kg(mesh)
    pipe = Pipeline(kg=kg)
    aligner = AlignmentHarness(mesh=mesh, kg=kg, config=agent_config(), chat_client=ScriptedChat(decide))
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue", context="Sốt xuất huyết Dengue lây qua muỗi vằn.")
    alignments = align(aligner, ext)
    assert alignments[0].mapping_type is MappingType.SYNONYM and alignments[0].requires_review

    result = pipe.enrich(ext, alignments)
    lexical = one(result, UpdateAction.ENRICH_LEXICAL)
    assert lexical.target_ref.id == DENGUE
    assert ReviewFlag.UPSTREAM_REVIEW_REQUESTED in lexical.review_flags
    pipe.validate_all()
    # V3 accepts the mapping (it is what the alignment says); the review flag keeps a human in the loop.
    assert pipe.status_of(lexical.proposal_id) is ProposalStatus.PENDING_REVIEW
    ontology = pipe.validations.latest_for(lexical.proposal_id).gate(GateId.V3_ONTOLOGY)
    assert ontology.status is GateStatus.PASS
