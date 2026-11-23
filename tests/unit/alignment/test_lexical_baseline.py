"""Paper ablation "w/o alignment (lexical matching)"."""

from builders import VI_DENGUE_ALIAS, AlignmentHarness, alignment_kg, alignment_mesh

from medevolve.alignment.lexical_baseline import LexicalMatchAdjudicator, lexical_matching_config
from medevolve.domain.enums import MappingType


def harness() -> AlignmentHarness:
    mesh = alignment_mesh()
    return AlignmentHarness(mesh=mesh, kg=alignment_kg(mesh, lexical_terms=[VI_DENGUE_ALIAS]),
                            config=lexical_matching_config(), adjudicator=LexicalMatchAdjudicator())


def test_exact_string_match_links_and_anything_else_is_nil():
    h = harness()
    exact = h.align("sốt xuất huyết")  # accepted local alias
    assert exact.mapping_type is MappingType.EXACT and exact.selected_target_uri == "mesh:PLACEHOLDER_DENGUE"
    assert exact.retrieval_methods == ["exact_alias"] and exact.adjudicator == "lexical-matching-ablation"
    # A spelling variant the full aligner would retrieve lexically/semantically is simply NIL here.
    assert h.align("sốt xuất-huyết dengue", mention_id="m2").mapping_type is MappingType.NIL


def test_lexical_ablation_has_its_own_policy_version():
    config = lexical_matching_config()
    assert config.retrieval.methods == ["exact_alias"] and config.policy_version.endswith("+lexical-ablation")
