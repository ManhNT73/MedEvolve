"""Stage 1 candidate generation (§6.2 steps 1–5)."""

import pytest
from builders import VI_DENGUE_ALIAS, alignment_kg, alignment_mesh

from medevolve.alignment import AlignmentPolicyConfig, CandidateIndex, Query
from medevolve.alignment.retrieval import EntryRole
from medevolve.alignment.text import fold_accents, match_key

LC_ID = "MEDE:LC:11111111-2222-3333-4444-555555555555"


def index(*, kg=None, embedder=None, **retrieval):
    config = AlignmentPolicyConfig().retrieval.model_copy(update=retrieval)
    mesh = alignment_mesh()
    return CandidateIndex(mesh, kg or alignment_kg(mesh), config, embedder=embedder)


def search(idx, *texts, origin="MENTION", lang=None):
    # Searches are scoped to the mention's language (local-layer-design.md); CJK text = a zh mention.
    lang = lang or ("zh" if any("一" <= ch <= "鿿" for t in texts for ch in t) else "vi")
    found, trace = idx.search([Query(t, origin) for t in texts], mention_language=lang)
    return {c.target_uri: c for c in found}, found, trace


def test_match_key_and_folding():
    assert match_key("  “Sốt  Xuất Huyết”. ") == "sốt xuất huyết"
    assert match_key("ＣＯＶＩＤ－１９") == "covid-19"  # NFKC folds full-width forms (common in zh text)
    assert fold_accents("sốt xuất huyết đỏ") == "sot xuat huyet do"
    assert fold_accents("登革热") == "登革热"


def test_exact_entry_term_with_role():
    by_uri, _, _ = search(index(), "Dengue Fever")
    cand = by_uri["mesh:PLACEHOLDER_DENGUE"]
    assert cand.primary_method == "exact_alias"
    assert cand.exact_matches[0].entry.role is EntryRole.PREFERRED_CONCEPT_TERM


def test_inactive_and_excluded_record_types_are_never_candidates():
    by_uri, _, _ = search(index(), "Obsolete Fixture Term")
    assert "mesh:PLACEHOLDER_OBSOLETE" not in by_uri
    by_uri, _, _ = search(index(candidate_record_types=["DESCRIPTOR"]), "FCX")
    assert "mesh:PLACEHOLDER_SCR_COMPOUND" not in by_uri


def test_vietnamese_without_diacritics_is_a_lexical_candidate_not_exact():
    by_uri, _, _ = search(index(kg=alignment_kg(lexical_terms=[VI_DENGUE_ALIAS])), "sot xuat huyet")
    cand = by_uri["mesh:PLACEHOLDER_DENGUE"]
    assert not cand.exact_matches
    assert cand.method_scores["lexical"] == 1.0


def test_chinese_without_spaces_found_by_character_ngrams():
    by_uri, _, _ = search(index(), "登革热病")
    assert "mesh:PLACEHOLDER_DENGUE" in by_uri
    assert by_uri["mesh:PLACEHOLDER_DENGUE"].primary_method == "lexical"


def test_unrelated_strings_stay_below_lexical_floor():
    by_uri, _, _ = search(index(), "头痛")
    assert by_uri == {}


def test_provenance_of_every_method_is_kept_and_exact_hits_rank_first():
    by_uri, ranked, trace = search(index(), "Dengue")
    dengue = by_uri["mesh:PLACEHOLDER_DENGUE"]
    # Exact on the preferred term AND lexical on its other terms ("Dengue Fever"): both kept.
    assert dengue.methods == ["exact_alias", "lexical"]
    assert dengue.primary_method == "exact_alias"
    assert {m.method for m in dengue.matches} == {"exact_alias", "lexical"}
    assert ranked[0].target_uri == "mesh:PLACEHOLDER_DENGUE"
    assert "mesh:PLACEHOLDER_DENGUE_VIRUS" in by_uri  # lexical neighbour kept as a candidate
    assert trace.hits_per_method["exact_alias"] >= 1
    assert all(c.fused_score > 0 for c in ranked)


def test_local_layer_is_indexed_with_status_filter():
    kg = alignment_kg(
        lexical_terms=[VI_DENGUE_ALIAS],
        local_concepts=[
            {"local_concept_id": LC_ID, "preferred_label": "sốt siêu vi", "language": "vi", "status": "PROVISIONAL"},
            {"local_concept_id": "MEDE:LC:99999999-2222-3333-4444-555555555555", "preferred_label": "bệnh cũ",
             "language": "vi", "status": "MERGED"},
        ],
    )
    idx = index(kg=kg)
    by_uri, _, _ = search(idx, "sốt siêu vi")
    assert by_uri[LC_ID].exact_matches[0].entry.role is EntryRole.LOCAL_LABEL
    by_uri, _, _ = search(idx, "sốt xuất huyết")
    assert by_uri["mesh:PLACEHOLDER_DENGUE"].exact_matches[0].entry.role is EntryRole.LOCAL_ALIAS
    by_uri, _, _ = search(idx, "bệnh cũ")
    assert not any(u.startswith("MEDE:LC:9999") for u in by_uri)


def test_official_language_coverage_ignores_local_aliases():
    idx = index(kg=alignment_kg(lexical_terms=[VI_DENGUE_ALIAS]))
    assert idx.covers_language("zh")  # fixture translation terms
    assert not idx.covers_language("vi")  # only a local alias, no official vi terms


def test_shortlist_keeps_every_exact_hit():
    idx = index(max_candidates_for_adjudication=1)
    _, ranked, _ = search(idx, "Cold")
    shortlist = idx.shortlist(ranked)
    assert {c.target_uri for c in shortlist} >= {"mesh:PLACEHOLDER_COMMON_COLD", "mesh:PLACEHOLDER_COLD_TEMPERATURE"}


class FakeEmbedder:
    """Maps chosen texts to fixed vectors; everything else is orthogonal noise."""

    def __init__(self, table):
        self.table = table

    def identity(self):
        return {"kind": "fake", "table": sorted(self.table)}

    def embed(self, texts):
        return [self.table.get(t, [0.0, 0.0, 1.0]) for t in texts]


def embedding_index(table, **retrieval):
    embedding = AlignmentPolicyConfig().retrieval.embedding.model_copy(
        update={"enabled": True, "model": "fake", "base_url": "http://fake"}
    )
    return index(embedder=FakeEmbedder(table), embedding=embedding, **retrieval)


def test_embedding_neighbours_respect_cosine_floor_and_identity():
    idx = embedding_index({"sốt siêu vi": [1.0, 0.0, 0.0], "Dengue": [0.99, 0.14, 0.0], "Fever": [0.3, 0.95, 0.0]})
    by_uri, _, _ = search(idx, "sốt siêu vi")
    assert set(by_uri) == {"mesh:PLACEHOLDER_DENGUE"}  # Fever's cosine (0.3) is below the 0.5 floor
    assert by_uri["mesh:PLACEHOLDER_DENGUE"].primary_method == "embedding"
    assert idx.identity()["embedder"]["kind"] == "fake"
    assert "embedding" in idx.active_methods


def test_enabled_embedding_requires_an_embedder():
    embedding = AlignmentPolicyConfig().retrieval.embedding.model_copy(
        update={"enabled": True, "model": "fake", "base_url": "http://fake"}
    )
    with pytest.raises(ValueError, match="no embedder"):
        index(embedding=embedding)


def test_mesh_part_is_built_once_per_snapshot_and_the_local_layer_per_revision():
    config = AlignmentPolicyConfig().retrieval
    mesh = alignment_mesh()
    before = CandidateIndex(mesh, alignment_kg(mesh), config)
    after = CandidateIndex(mesh, alignment_kg(mesh, revision=2, lexical_terms=[VI_DENGUE_ALIAS]), config)
    assert after._mesh is before._mesh  # shared: MeSH does not change between revisions
    assert "mesh:PLACEHOLDER_DENGUE" not in search(before, "sốt xuất huyết")[0]
    alias = search(after, "sốt xuất huyết")[0]["mesh:PLACEHOLDER_DENGUE"]
    assert alias.exact_matches[0].entry.role is EntryRole.LOCAL_ALIAS
    assert {e.role for e in after.entries_for("mesh:PLACEHOLDER_DENGUE")} >= {EntryRole.LOCAL_ALIAS,
                                                                              EntryRole.RECORD_PREFERRED}
    # A different retrieval config is a different MeSH part.
    other = CandidateIndex(mesh, alignment_kg(mesh), config.model_copy(update={"candidate_record_types": ["DESCRIPTOR"]}))
    assert other._mesh is not before._mesh
