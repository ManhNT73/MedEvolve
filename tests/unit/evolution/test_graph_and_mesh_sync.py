"""Graph projection reader parity and MeSH release import (§9.4, §14.5, E2E-06)."""

import copy
import json
from pathlib import Path

import pytest
from builders import DENGUE, KG_REVISION, EvolutionPipeline, ExtractionBuilder, alignment, alignment_mesh, one

from medevolve.domain.enums import ActorRole, Language, RefKind, UpdateAction
from medevolve.domain.evolution import ApplyOutcome, EdgeKey, EdgeType, NodeKey, NodeLabel, UpdateKind
from medevolve.domain.refs import Ref
from medevolve.evolution import MeshSyncService
from medevolve.mesh import kg_mesh_records, mesh_snapshot_from_data
from medevolve.persistence.graph_memory import GraphSnapshot, InMemoryGraphStore
from medevolve.persistence.memory import InMemoryKGSnapshot, InMemoryOutbox, InMemoryUpdateEventRepository

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
COLD = "mesh:PLACEHOLDER_COMMON_COLD"
FEVER_ID = "mesh:PLACEHOLDER_FEVER"


def _views(reader):
    terms = sorted((t.term_id, t.surface_norm, t.language, t.term_type, t.denotes, t.evidence_ids)
                   for t in reader.all_lexical_terms())
    concepts = sorted((c.local_concept_id, c.label_norm, c.language, c.status) for c in reader.all_local_concepts())
    return terms, concepts


@pytest.mark.parametrize("fixture", ["enrichment/kg_snapshot.json", "alignment/kg_snapshot.json"])
def test_graph_snapshot_reads_exactly_like_the_fixture_reader(fixture):
    data = json.loads((FIXTURES / fixture).read_text(encoding="utf-8"))
    expected, actual = InMemoryKGSnapshot(data), InMemoryGraphStore.from_kg_fixture(data).snapshot()
    assert (actual.revision, actual.mesh_snapshot_id) == (expected.revision, expected.mesh_snapshot_id)
    assert _views(actual) == _views(expected)
    for rec in data.get("mesh_records", []):
        ref = Ref(kind=RefKind.MESH_RECORD, id=rec["mesh_uri"])
        assert actual.concept_exists(ref) == expected.concept_exists(ref)
        for term in rec.get("terms", []):
            args = (ref, term["label"].casefold(), Language(term["lang"]))
            assert actual.official_term_exists(*args) == expected.official_term_exists(*args)


def _mesh_b(mesh_a):
    data = {
        "mesh_snapshot_id": "mesh-2027-snapshot-B",
        "release_identifier": "fixture-2027-B",
        "records": [],
    }
    for record in mesh_a.records():
        raw = json.loads(record.model_dump_json())
        if record.mesh_id == "PLACEHOLDER_COMMON_COLD":
            continue  # removed from the release
        if record.mesh_id == "PLACEHOLDER_DENGUE":
            raw["concepts"][0]["terms"].append({"label": "Break-bone Fever (fixture)", "lang": "en"})
        data["records"].append(raw)
    return mesh_snapshot_from_data(data, source_name="mesh_b.json")


def _synced_graph():
    mesh_a = alignment_mesh()
    graph = InMemoryGraphStore.from_kg_fixture({
        "revision": KG_REVISION,
        "mesh_snapshot_id": mesh_a.snapshot_id,
        "mesh_records": kg_mesh_records(mesh_a),
        "lexical_terms": [
            {"term_id": "lt_cold", "surface": "cảm lạnh", "lang": "vi", "denotes": [COLD]},
            {"term_id": "lt_sxh", "surface": "sốt xuất huyết", "lang": "vi", "denotes": ["mesh:PLACEHOLDER_DENGUE"]},
        ],
        "descriptions": [{"description_id": "d_fever", "target": FEVER_ID, "text": "Mô tả.", "lang": "vi"}],
    })
    events, outbox = InMemoryUpdateEventRepository(), InMemoryOutbox()
    return mesh_a, graph, MeshSyncService(graph=graph, events=events, outbox=outbox), events, outbox


def test_mesh_import_is_a_separate_revision_that_flags_mappings_without_remapping():
    mesh_a, graph, sync, events, outbox = _synced_graph()
    mesh_b = _mesh_b(mesh_a)
    assert sync.diff(mesh_b)["removed"] == [COLD] and sync.diff(mesh_b)["terms_changed"] == ["mesh:PLACEHOLDER_DENGUE"]

    with pytest.raises(PermissionError):
        sync.import_snapshot(mesh_b, actor_id="worker", role=ActorRole.KG_WRITER)
    event = sync.import_snapshot(mesh_b, actor_id="nlm-sync", role=ActorRole.MESH_SYNC_SERVICE)
    assert event.kind is UpdateKind.MESH_IMPORT and event.proposal_id is None
    assert (graph.revision, graph.mesh_snapshot_id) == (KG_REVISION + 1, "mesh-2027-snapshot-B")

    cold = graph.state.node(NodeKey(label=NodeLabel.MESH_RECORD, id=COLD))
    assert cold["record_status"] == "OBSOLETE"  # kept for history, not deleted
    lt_cold = NodeKey(label=NodeLabel.LEXICAL_TERM, id="lt_cold")
    edge = graph.state.edge(EdgeKey(type=EdgeType.DENOTES, source=lt_cold, target=NodeKey(label=NodeLabel.MESH_RECORD, id=COLD)))
    assert edge["mapping_review_status"] == "NEEDS_REVIEW" and edge["record_status"] == "NEEDS_REVALIDATION"
    assert [e for e, _ in graph.state.iter_edges(types=[EdgeType.DENOTES], source=lt_cold)] == [
        EdgeKey(type=EdgeType.DENOTES, source=lt_cold, target=NodeKey(label=NodeLabel.MESH_RECORD, id=COLD))
    ]  # §9.4 step 5: not moved to the "nearest" concept
    sxh = graph.state.edge(EdgeKey(type=EdgeType.DENOTES, source=NodeKey(label=NodeLabel.LEXICAL_TERM, id="lt_sxh"),
                                   target=NodeKey(label=NodeLabel.MESH_RECORD, id="mesh:PLACEHOLDER_DENGUE")))
    assert sxh["mapping_review_reason"] == "MESH_TERMS_CHANGED" and sxh["record_status"] == "ACTIVE"
    assert graph.state.edge(EdgeKey(type=EdgeType.DESCRIBES, source=NodeKey(label=NodeLabel.DESCRIPTION, id="d_fever"),
                                    target=NodeKey(label=NodeLabel.MESH_RECORD, id=FEVER_ID))).get("mapping_review_status") is None

    [msg] = [e["payload"] for e in outbox.events if e["event_type"] == "mesh.snapshot.updated"]
    assert msg["previous_mesh_snapshot_id"] == "mesh-2026-snapshot-A" and msg["diff_counts"]["removed"] == 1
    assert msg["affected_local_refs"] == ["LexicalTerm:lt_cold", "LexicalTerm:lt_sxh"]

    now, before = graph.snapshot(), graph.snapshot(KG_REVISION)
    cold_ref = Ref(kind=RefKind.MESH_RECORD, id=COLD)
    assert not now.concept_exists(cold_ref) and before.concept_exists(cold_ref)  # old snapshot reproducible
    assert before.mesh_snapshot_id == "mesh-2026-snapshot-A"
    assert now.official_term_exists(Ref(kind=RefKind.MESH_RECORD, id="mesh:PLACEHOLDER_DENGUE"),
                                     "break-bone fever (fixture)", Language.EN)

    # Idempotent: the same release is imported once.
    assert sync.import_snapshot(mesh_b, actor_id="nlm-sync", role=ActorRole.MESH_SYNC_SERVICE) == event
    assert graph.revision == KG_REVISION + 1 and len(events) == 1


def test_proposal_decided_on_the_old_mesh_snapshot_is_not_applied_after_an_import():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    lexical = one(pl.enrich(ext, [alignment("m1", "EXACT", DENGUE)]), UpdateAction.ENRICH_LEXICAL)
    pl.validate_all()
    data = {"mesh_snapshot_id": "mesh-test-snapshot-2", "records": [
        {"mesh_id": m, "record_type": "DESCRIPTOR", "preferred_label": label,
         "concepts": [{"preferred": True, "terms": [{"label": label}]}]}
        for m, label in (("PLACEHOLDER_DENGUE", "Dengue"), ("PLACEHOLDER_FEVER", "Fever"))]}
    sync = MeshSyncService(graph=pl.graph, events=pl.update_events, outbox=pl.outbox)
    sync.import_snapshot(mesh_snapshot_from_data(data), actor_id="nlm-sync", role=ActorRole.MESH_SYNC_SERVICE)

    out = pl.apply(lexical.proposal_id)
    assert out.outcome is ApplyOutcome.CONFLICT and out.codes == ["MESH_SNAPSHOT_CHANGED"]
    # Revalidation on the new snapshot rejects it (re-alignment needed), never a blind apply.
    revalidated = pl.validator(kg=pl.refresh()).validate(lexical.proposal_id, reason="apply.409")
    assert "MESH_SNAPSHOT_MISMATCH" in revalidated.result.reasons


def test_graph_history_reconstructs_every_revision():
    pl = EvolutionPipeline()
    ext = ExtractionBuilder()
    ext.mention("m1", "Sốt xuất huyết Dengue")
    ext.mention("m2", "sốt", entity_type="SYMPTOM_OR_SIGN")
    pl.enrich(ext, [alignment("m1", "EXACT", DENGUE), alignment("m2", "EXACT", "mesh:PLACEHOLDER_FEVER")])
    pl.validate_all()
    pl.apply_accepted()
    assert pl.graph.revision == KG_REVISION + 2
    for r in range(KG_REVISION, KG_REVISION + 3):
        assert pl.graph.to_fixture(r)["revision"] == r
        assert len(pl.graph.to_fixture(r)["lexical_terms"]) == r - KG_REVISION
    assert pl.graph.to_fixture(KG_REVISION + 2) == pl.graph.state.to_fixture()
    with pytest.raises(KeyError):
        pl.graph.state_at(KG_REVISION - 1)
    base = copy.deepcopy(pl.graph.to_fixture(KG_REVISION))
    assert base["lexical_terms"] == []


def test_official_layer_is_shared_read_only_and_copied_on_write():
    _, graph, _, _, _ = _synced_graph()
    state, fork = graph.state, graph.state.copy()
    assert fork.nodes.official is state.nodes.official  # MeSH (~1M entries with SCRs) is not deep-copied
    key = (NodeLabel.MESH_RECORD.value, COLD)
    with pytest.raises(TypeError):
        state.nodes[key]["record_status"] = "OBSOLETE"  # in-place edits of official records fail at once
    token = state.official_token
    fork.nodes[key] = {**fork.nodes[key], "record_status": "OBSOLETE"}  # what a MeSH import does
    assert fork.official_token != token and state.official_token == token
    assert state.nodes[key]["record_status"] == "ACTIVE"
    cold = Ref(kind=RefKind.MESH_RECORD, id=COLD)
    assert graph.snapshot().concept_exists(cold)
    assert not GraphSnapshot(fork).concept_exists(cold)  # the cached official index follows the version
