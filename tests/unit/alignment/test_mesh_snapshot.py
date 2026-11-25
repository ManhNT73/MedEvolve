"""MeSH snapshot: native record types (§2.1), read-only, pinned by digest (D3), NLM XML import."""

import json
from pathlib import Path

import pytest
from builders import alignment_mesh
from pydantic import ValidationError

from medevolve.mesh import (
    MeshConceptRelation,
    MeshRecordType,
    kg_mesh_records,
    load_mesh_json,
    load_nlm_xml,
    mesh_snapshot_from_data,
)

ROOT = Path(__file__).resolve().parents[3]


def test_rich_fixture_keeps_native_structure():
    mesh = alignment_mesh()
    dengue = mesh.get("mesh:PLACEHOLDER_DENGUE")
    assert dengue.record_type is MeshRecordType.DESCRIPTOR
    assert dengue.preferred_concept.terms[0].record_preferred
    narrower = [c for c in dengue.concepts if not c.preferred]
    assert narrower[0].relation_to_preferred is MeshConceptRelation.NARROWER
    assert dengue.scope_note
    # Hierarchy comes only from official tree numbers.
    assert [p.preferred_label for p in mesh.parents(dengue)] == ["Virus Diseases"]


def test_scr_inherits_tree_of_mapped_descriptor():
    mesh = alignment_mesh()
    scr = mesh.get("mesh:PLACEHOLDER_SCR_COMPOUND")
    assert scr.record_type is MeshRecordType.SCR
    assert scr.tree_numbers == ()
    assert mesh.tree_numbers(scr) == ("D02.065.040",)
    assert [p.uri for p in mesh.parents(scr)] == ["mesh:PLACEHOLDER_ACETAMINOPHEN"]


def test_simple_kg_fixture_form_loads():
    mesh = load_mesh_json(ROOT / "tests/fixtures/enrichment/kg_snapshot.json")
    assert mesh.snapshot_id == "mesh-2026-snapshot-A"
    assert mesh.get("mesh:PLACEHOLDER_DENGUE").preferred_label == "Dengue"


def test_snapshot_is_read_only():
    mesh = alignment_mesh()
    record = mesh.get("mesh:PLACEHOLDER_FEVER")
    with pytest.raises(ValidationError):
        record.preferred_label = "changed"
    with pytest.raises(TypeError):
        mesh._by_uri["mesh:NEW"] = record  # MappingProxyType
    assert not any(name.startswith(("add", "set", "update", "delete")) for name in dir(mesh))


def test_digest_pins_content():
    data = json.loads((ROOT / "tests/fixtures/alignment/mesh_snapshot.json").read_text(encoding="utf-8"))
    a = mesh_snapshot_from_data(data)
    data["records"][0]["concepts"][0]["terms"].append({"label": "Another Term"})
    b = mesh_snapshot_from_data(data)
    assert a.manifest.source_digest != b.manifest.source_digest
    assert a.manifest.record_count == len(a)


def test_record_needs_exactly_one_preferred_concept():
    with pytest.raises(ValidationError, match="exactly one preferred concept"):
        mesh_snapshot_from_data({"mesh_snapshot_id": "s", "records": [
            {"mesh_id": "D000001", "concepts": [{"preferred": True, "terms": [{"label": "A"}]},
                                                {"preferred": True, "terms": [{"label": "B"}]}]}]})


def test_record_type_inferred_from_unique_identifier():
    mesh = mesh_snapshot_from_data({"mesh_snapshot_id": "s", "mesh_records": [
        {"mesh_uri": "mesh:D000001", "terms": [{"label": "A", "lang": "en"}]},
        {"mesh_uri": "mesh:C000002", "terms": [{"label": "B", "lang": "en"}]},
    ]})
    assert mesh.get("mesh:D000001").record_type is MeshRecordType.DESCRIPTOR
    assert mesh.get("mesh:C000002").record_type is MeshRecordType.SCR


def test_kg_projection_carries_every_term():
    records = {r["mesh_uri"]: r for r in kg_mesh_records(alignment_mesh())}
    labels = {t["label"] for t in records["mesh:PLACEHOLDER_DENGUE"]["terms"]}
    assert {"Dengue", "Dengue Fever", "登革热", "Severe Dengue"} <= labels
    assert "mesh:PLACEHOLDER_OBSOLETE" not in records


DESC_XML = """<?xml version="1.0"?>
<DescriptorRecordSet LanguageCode="eng">
 <DescriptorRecord DescriptorClass="1">
  <DescriptorUI>D000001</DescriptorUI>
  <DescriptorName><String>Fixture Disease</String></DescriptorName>
  <PharmacologicalActionList><PharmacologicalAction><DescriptorReferredTo><DescriptorUI>D999999</DescriptorUI></DescriptorReferredTo></PharmacologicalAction></PharmacologicalActionList>
  <TreeNumberList><TreeNumber>C01.001</TreeNumber></TreeNumberList>
  <ConceptList>
   <Concept PreferredConceptYN="Y">
    <ConceptUI>M0000001</ConceptUI>
    <ScopeNote>Fixture scope note.
    </ScopeNote>
    <ConceptRelationList>
     <ConceptRelation RelationName="NRW"><Concept1UI>M0000001</Concept1UI><Concept2UI>M0000002</Concept2UI></ConceptRelation>
    </ConceptRelationList>
    <TermList>
     <Term ConceptPreferredTermYN="Y" IsPermutedTermYN="N" RecordPreferredTermYN="Y"><TermUI>T1</TermUI><String>Fixture Disease</String></Term>
     <Term ConceptPreferredTermYN="N" IsPermutedTermYN="N" RecordPreferredTermYN="N"><TermUI>T2</TermUI><String>Disease, Fixture</String></Term>
     <Term ConceptPreferredTermYN="N" IsPermutedTermYN="Y" RecordPreferredTermYN="N"><TermUI>T3</TermUI><String>Permuted Fixture</String></Term>
    </TermList>
   </Concept>
   <Concept PreferredConceptYN="N">
    <ConceptUI>M0000002</ConceptUI>
    <TermList><Term ConceptPreferredTermYN="Y" IsPermutedTermYN="N" RecordPreferredTermYN="N"><TermUI>T4</TermUI><String>Severe Fixture Disease</String></Term></TermList>
   </Concept>
  </ConceptList>
 </DescriptorRecord>
</DescriptorRecordSet>
"""

SUPP_XML = """<?xml version="1.0"?>
<SupplementalRecordSet LanguageCode="eng">
 <SupplementalRecord SCRClass="1">
  <SupplementalRecordUI>C000010</SupplementalRecordUI>
  <SupplementalRecordName><String>fixture compound</String></SupplementalRecordName>
  <HeadingMappedToList><HeadingMappedTo><DescriptorReferredTo><DescriptorUI>*D000001</DescriptorUI></DescriptorReferredTo></HeadingMappedTo></HeadingMappedToList>
  <ConceptList><Concept PreferredConceptYN="Y"><ConceptUI>M0000010</ConceptUI>
   <TermList><Term ConceptPreferredTermYN="Y" IsPermutedTermYN="N" RecordPreferredTermYN="Y"><TermUI>T10</TermUI><String>fixture compound</String></Term></TermList>
  </Concept></ConceptList>
 </SupplementalRecord>
</SupplementalRecordSet>
"""


def test_nlm_xml_import(tmp_path):
    desc, supp = tmp_path / "desc.xml", tmp_path / "supp.xml"
    desc.write_text(DESC_XML, encoding="utf-8")
    supp.write_text(SUPP_XML, encoding="utf-8")
    mesh = load_nlm_xml(desc, supp, mesh_snapshot_id="mesh-fixture-xml", release_identifier="fixture")
    record = mesh.get("mesh:D000001")
    assert record.preferred_label == "Fixture Disease"
    assert record.tree_numbers == ("C01.001",)
    assert record.scope_note == "Fixture scope note."
    assert [t.label for t in record.preferred_concept.terms] == ["Fixture Disease", "Disease, Fixture"]
    severe = next(c for c in record.concepts if not c.preferred)
    assert severe.relation_to_preferred is MeshConceptRelation.NARROWER
    scr = mesh.get("mesh:C000010")
    assert scr.record_type is MeshRecordType.SCR and scr.mapped_to == ("mesh:D000001",)
    assert mesh.manifest.source_files == ("desc.xml", "supp.xml")
    # Same files -> same pin; any byte change -> different pin.
    assert load_nlm_xml(desc, supp, mesh_snapshot_id="x").manifest.source_digest == mesh.manifest.source_digest
    supp.write_text(SUPP_XML.replace("fixture compound", "fixture compound 2"), encoding="utf-8")
    assert load_nlm_xml(desc, supp, mesh_snapshot_id="x").manifest.source_digest != mesh.manifest.source_digest


def test_default_names_tell_descriptor_only_and_scr_snapshots_apart():
    from medevolve.mesh import nlm_release_names

    assert nlm_release_names("data/mesh/desc2026.xml") == ("mesh-desc2026", "desc2026.xml")
    assert nlm_release_names("data/mesh/desc2026.xml", "data/mesh/supp2026.xml") == (
        "mesh-desc2026-supp2026", "desc2026.xml+supp2026.xml")
