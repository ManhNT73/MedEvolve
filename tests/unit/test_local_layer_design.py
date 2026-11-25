"""Local layer design (local-layer-design.md, 2026-11-26): language scope VI–EN / VI–VI / ZH–EN / ZH–ZH
in modules 3–6, the MeSH-compatible local concept record, information objects and the concept view."""

import copy

import pytest
from builders import (
    BASE_KG,
    DENGUE,
    FEVER,
    EvolutionPipeline,
    ExtractionBuilder,
    Harness,
    alignment,
    alignment_kg,
    alignment_mesh,
    by_action,
    kg_snapshot,
    one,
)

from medevolve.alignment import AlignmentPolicyConfig, CandidateIndex
from medevolve.alignment.retrieval import Query
from medevolve.domain.enums import GateId, Language, ProposalStatus, RefKind, UpdateAction
from medevolve.domain.evolution import ApplyOutcome, NodeKey, NodeLabel
from medevolve.domain.local_layer import (
    LocalConceptRecord,
    OutputGroup,
    concept_pair_allowed,
    local_pair_allowed,
)
from medevolve.domain.refs import Ref
from medevolve.enrichment.agent import ConceptCandidate, LocalConceptIndex
from medevolve.evolution import GraphQueries
from medevolve.evolution.invariants import check_language_scope

LC_VI = "MEDE:LC:00000000-0000-4000-8000-0000000000a1"
LC_VI_2 = "MEDE:LC:00000000-0000-4000-8000-0000000000a2"
LC_ZH = "MEDE:LC:00000000-0000-4000-8000-0000000000b1"
MESH = Ref(kind=RefKind.MESH_RECORD, id=DENGUE)


def _local(ref_id: str) -> Ref:
    return Ref(kind=RefKind.LOCAL_CONCEPT, id=ref_id)


# ------------------------------------------------------------------ domain


@pytest.mark.parametrize(
    ("info", "target", "target_lang", "allowed"),
    [
        ("vi", MESH, None, True),  # VI–EN
        ("zh", MESH, None, True),  # ZH–EN
        ("vi", _local(LC_VI), "vi", True),  # VI–VI
        ("zh", _local(LC_ZH), "zh", True),  # ZH–ZH
        ("vi", _local(LC_ZH), "zh", False),  # VI–ZH
        ("zh", _local(LC_VI), "vi", False),  # ZH–VI
        ("mixed", _local(LC_VI), "vi", False),  # local concepts only from vi/zh information
        ("mixed", MESH, None, True),
    ],
)
def test_only_the_four_language_pairs_are_allowed(info, target, target_lang, allowed):
    assert concept_pair_allowed(info, target, target_lang) is allowed


def test_local_concepts_pair_only_within_one_language():
    assert local_pair_allowed("vi", "vi") and local_pair_allowed("zh", "zh")
    assert not local_pair_allowed("vi", "zh") and not local_pair_allowed("en", "en")


def test_local_record_reuses_the_mesh_structure_without_official_identifiers():
    record = LocalConceptRecord.model_validate({
        "concept_id": LC_VI, "preferred_label": "hậu covid", "language": "vi", "status": "PROVISIONAL",
        "concepts": [{"preferred": True, "terms": [{"label": "hậu covid", "lang": "vi", "record_preferred": True}]}],
    })
    assert record.record_type == "LOCAL" and record.origin == "MEDEVOLVE" and record.tree_numbers == []
    with pytest.raises(ValueError):  # no official tree number
        LocalConceptRecord.model_validate({**record.model_dump(), "tree_numbers": ["C01"]})
    with pytest.raises(ValueError):  # local concepts come from vi/zh sources only
        LocalConceptRecord.model_validate({**record.model_dump(), "language": "en"})
    with pytest.raises(ValueError):  # exactly one preferred concept, as in MeSH
        LocalConceptRecord.model_validate({**record.model_dump(), "concepts": [
            {"preferred": False, "terms": [{"label": "x", "lang": "vi"}]}]})


# ------------------------------------------------------------------ Module 3


def _scoped_kg(mesh):
    return alignment_kg(
        mesh,
        local_concepts=[
            {"local_concept_id": LC_VI, "preferred_label": "long covid", "language": "vi"},
            {"local_concept_id": LC_ZH, "preferred_label": "long covid", "language": "zh"},
        ],
        lexical_terms=[{"term_id": "lt_zh_dengue", "surface": "登革热", "lang": "zh", "term_type": "SYNONYM",
                        "denotes": [DENGUE], "evidence_ids": ["ev_zh"]}],
    )


def test_retrieval_is_scoped_to_the_original_mention_language_not_the_query_language():
    mesh = alignment_mesh()
    idx = CandidateIndex(mesh, _scoped_kg(mesh), AlignmentPolicyConfig().retrieval)

    # An English query written by an agent for a VI mention still only reaches VI local concepts.
    for origin, lang in (("MENTION", "vi"), ("AGENT_SEARCH", "en")):
        found, _ = idx.search([Query("long covid", origin, lang=lang)], mention_language="vi")
        uris = {c.target_uri for c in found}
        assert LC_VI in uris and LC_ZH not in uris
    found, _ = idx.search([Query("long covid", "AGENT_SEARCH", lang="en")], mention_language="zh")
    assert {LC_ZH} <= {c.target_uri for c in found} and LC_VI not in {c.target_uri for c in found}

    # A ZH alias of a MeSH concept serves ZH mentions only (no VI–ZH comparison).
    zh_hits, _ = idx.search([Query("登革热")], mention_language="zh")
    assert any(m.entry.lang == "zh" and m.entry.source == "MEDEVOLVE" for c in zh_hits for m in c.matches)
    vi_hits, _ = idx.search([Query("登革热")], mention_language="vi")
    assert not any(m.entry.lang == "zh" for c in vi_hits for m in c.matches)
    assert all(e.lang != "zh" or e.source != "MEDEVOLVE" for e in idx.entries_for(DENGUE, mention_language="vi"))

    # A mention in neither language only reaches the English MeSH side.
    mixed, _ = idx.search([Query("long covid")], mention_language="mixed")
    assert not {LC_VI, LC_ZH} & {c.target_uri for c in mixed}


# ------------------------------------------------------------------ Module 4


def test_enrichment_agent_index_never_offers_a_local_concept_of_the_other_language():
    index = LocalConceptIndex([
        ConceptCandidate(ref=_local(LC_VI), preferred_label="hậu covid", language="vi", status="PROVISIONAL"),
        ConceptCandidate(ref=_local(LC_ZH), preferred_label="hậu covid", language="zh", status="PROVISIONAL"),
    ], ngram_sizes=[2, 3], min_similarity=0.3)
    assert [c.ref.id for c in index.search(["hậu covid"], language="vi", limit=5)] == [LC_VI]
    assert [c.ref.id for c in index.search(["hậu covid"], language="zh", limit=5)] == [LC_ZH]


def test_merge_local_is_only_proposed_within_one_language():
    kg = kg_snapshot(local_concepts=[
        {"local_concept_id": LC_VI, "preferred_label": "sốt virus", "language": "vi"},
        {"local_concept_id": LC_VI_2, "preferred_label": "sốt vi rút", "language": "vi"},
        {"local_concept_id": LC_ZH, "preferred_label": "病毒热", "language": "zh"},
    ])
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt virus")
    candidates = [
        {"target_uri": LC_VI, "retrieval_score": 0.95, "semantic_relation": "EXACT", "method": "exact_alias"},
        {"target_uri": LC_VI_2, "retrieval_score": 0.9, "semantic_relation": "SYNONYM", "method": "lexical"},
        {"target_uri": LC_ZH, "retrieval_score": 0.9, "semantic_relation": "SYNONYM", "method": "embedding"},
    ]
    result = Harness(kg).run(ext.build(), [alignment("m1", "EXACT", LC_VI, candidates=candidates)])
    [merge] = by_action(result, UpdateAction.MERGE_LOCAL)
    assert merge.payload["merged_ref"]["id"] == LC_VI_2
    assert merge.output_group is OutputGroup.CONCEPT_GRAPH


def test_proposals_are_grouped_into_information_objects_and_concept_graph():
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.mention("m3", "hội chứng hậu sốt")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2")
    result = Harness().run(ext.build(), [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER),
                                         alignment("m3", "NIL")])
    claim = one(result, UpdateAction.ENRICH_CLAIM)
    assert claim.payload["language"] == "vi" and claim.output_group is OutputGroup.INFORMATION_OBJECT
    assert all(p.output_group is OutputGroup.INFORMATION_OBJECT for p in by_action(result, UpdateAction.ENRICH_LEXICAL))
    assert one(result, UpdateAction.CREATE_PROVISIONAL).output_group is OutputGroup.CONCEPT_GRAPH


# ------------------------------------------------------------------ Module 5


def _with_local(pl_data: dict) -> dict:
    data = copy.deepcopy(BASE_KG)
    data["local_concepts"] = pl_data
    return data


def test_validation_rejects_vi_information_attached_to_a_zh_local_concept():
    pl = EvolutionPipeline(_with_local([{"local_concept_id": LC_ZH, "preferred_label": "病毒热", "language": "zh"}]))
    ext = ExtractionBuilder()
    ext.mention("m1", "sốt virus")
    ext.description("d1", "m1", "Sốt virus là tình trạng sốt do virus.")
    # A forged/stale alignment that ignores the language scope (Module 3 would never produce it).
    result = pl.enrich(ext, [alignment("m1", "EXACT", LC_ZH)])
    lexical = one(result, UpdateAction.ENRICH_LEXICAL)
    desc = one(result, UpdateAction.ENRICH_DESCRIPTION)
    pl.validate_all()
    for p in (lexical, desc):
        assert pl.status_of(p.proposal_id) is ProposalStatus.REJECTED
        run = pl.validations.latest_for(p.proposal_id)
        v3 = next(g for g in run.gates if g.gate is GateId.V3_ONTOLOGY)
        assert "LANGUAGE_PAIR_NOT_ALLOWED" in v3.codes


# ------------------------------------------------------------------ Module 6 + read side


def test_new_local_concept_is_written_as_a_mesh_compatible_record_with_its_local_information():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "hội chứng hậu sốt")
    ext.description("d1", "m1", "Hội chứng hậu sốt là tình trạng mệt mỏi kéo dài sau sốt.")
    result = pl.enrich(ext, [alignment("m1", "NIL")])
    create = one(result, UpdateAction.CREATE_PROVISIONAL)
    pl.validate_all()
    pl.approve(create.proposal_id, reason="New local concept confirmed.")
    [applied] = [r for r in pl.apply_accepted() if r.proposal_id == create.proposal_id]
    assert applied.outcome is ApplyOutcome.APPLIED

    lc_id = create.payload["proposed_local_concept_id"]
    node = pl.graph.state.node(NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=lc_id))
    assert node["record_type"] == "LOCAL" and node["tree_numbers"] == []
    [unit] = node["concepts"]
    assert unit["preferred"] and unit["terms"][0]["label"] == "hội chứng hậu sốt" and unit["terms"][0]["record_preferred"]

    # The description depends on the new concept: validated and applied once it exists.
    pl.refresh()
    pl.validate_all()
    for p in pl.ledger.all():
        if p.action is UpdateAction.ENRICH_DESCRIPTION and pl.status_of(p.proposal_id) is ProposalStatus.PENDING_REVIEW:
            pl.approve(p.proposal_id)
    pl.apply_accepted()

    view = GraphQueries(pl.graph, pl.update_events).concept_view(lc_id)
    assert view.layer == "LOCAL"
    record = LocalConceptRecord.model_validate(view.concept)
    assert record.language is Language.VI and record.preferred_label == "hội chứng hậu sốt"
    [desc] = view.local_information.descriptions
    assert desc.language == "vi" and desc.target_ref.id == lc_id and desc.evidence
    assert record.scope_note == desc.text  # an accepted DEFINITION is the record's scope note
    assert check_language_scope(pl.graph.state) == []


def test_mesh_concept_view_returns_aliases_descriptions_and_claims_as_local_information():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    ext.description("d1", "m1", "Mô tả ví dụ cho fixture.")
    ext.claim("c1", "m1", "HAS_SYMPTOM", "m2")
    pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", FEVER)])
    pl.validate_all()
    for p in pl.ledger.all():
        if pl.status_of(p.proposal_id) is ProposalStatus.PENDING_REVIEW:
            pl.approve(p.proposal_id)
    pl.apply_accepted()

    queries = GraphQueries(pl.graph, pl.update_events)
    view = queries.concept_view(DENGUE)
    assert view.layer == "MESH" and view.concept["mesh_id"] == DENGUE.removeprefix("mesh:")
    info = view.local_information
    assert [a.surface for a in info.aliases] == ["Sốt xuất huyết Dengue"] and info.aliases[0].language == "vi"
    assert [d.text for d in info.descriptions] == ["Mô tả ví dụ cho fixture."]
    [claim] = info.claims
    assert claim.role == "SUBJECT" and claim.predicate == "HAS_SYMPTOM" and claim.language == "vi"
    assert claim.object_ref.id == FEVER and claim.evidence
    assert {v.ref.id for v in queries.export_local_layer()} >= {DENGUE, FEVER}


def test_language_scope_invariant_flags_a_cross_language_alias():
    data = _with_local([{"local_concept_id": LC_ZH, "preferred_label": "病毒热", "language": "zh"}])
    data["lexical_terms"] = [{"term_id": "lt_vi", "surface": "sốt virus", "lang": "vi", "denotes": [LC_ZH]}]
    pl = EvolutionPipeline(data)
    [violation] = check_language_scope(pl.graph.state)
    assert violation.code == "LANGUAGE_SCOPE_VIOLATED"
