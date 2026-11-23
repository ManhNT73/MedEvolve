"""§17.4 entity-alignment metrics and the gold runner."""

import json

from builders import ALIGNMENT_FIXTURES, AlignmentHarness, alignment
from medevolve.alignment.evaluation import GoldAlignment, evaluate, load_gold, run_gold
from medevolve.domain.enums import MappingType
from medevolve.persistence.memory import InMemoryKGSnapshot

A, B = "mesh:PLACEHOLDER_A", "mesh:PLACEHOLDER_B"


def gold(i, mapping, uri=None):
    return GoldAlignment(instance_id=f"g{i}", language="vi", source_text="x", entity_mention="x", entity_type="T",
                         mesh_snapshot_id="s", kg_revision_before=1, gold_mapping_type=mapping, gold_mesh_uri=uri,
                         adjudication_status="AUTHOR_SYNTHETIC")


def pred(i, mapping, uri=None, cands=()):
    candidates = [{"target_uri": u, "retrieval_score": 0.1, "method": "lexical", "retrieval_rank": r}
                  for r, u in enumerate(cands, start=1)]
    return alignment(f"g{i}", mapping, uri, candidates=candidates or None)


def test_metrics_on_hand_made_predictions():
    pairs = [
        (gold(1, "EXACT", A), pred(1, "EXACT", A, [A, B])),       # correct link
        (gold(2, "SYNONYM", A), pred(2, "AMBIGUOUS", None, [B, A])),  # abstained, gold at rank 2
        (gold(3, "RELATED", B), pred(3, "SYNONYM", A, [A, B])),   # false exact match
        (gold(4, "NIL"), pred(4, "NIL")),                          # correct NIL
        (gold(5, "SYNONYM", B), pred(5, "NIL")),                   # missed: wrong NIL
    ]
    m = evaluate(pairs, ks=(1, 2))
    assert m["linkable_gold"] == 3
    assert m["accuracy@1"] == round(1 / 3, 4)
    assert m["recall@1"] == round(1 / 3, 4) and m["recall@2"] == round(2 / 3, 4)
    assert m["predicted_equivalences"] == 2 and m["false_exact_match_rate"] == 0.5
    assert m["nil"] == {"precision": 0.5, "recall": 1.0, "f1": round(2 / 3, 4)}
    assert m["confusion"]["SYNONYM"] == {"AMBIGUOUS": 1, "NIL": 1}
    assert 0 < m["label_macro_f1"] < 1


def test_rule_baseline_on_dev_gold_never_links_a_wrong_concept():
    data = json.loads((ALIGNMENT_FIXTURES / "gold_dev.json").read_text(encoding="utf-8"))
    kg = InMemoryKGSnapshot.from_json_file(ALIGNMENT_FIXTURES / "kg_snapshot.json")
    h = AlignmentHarness(kg=kg)
    pairs, failed = run_gold(h.service(), load_gold(data))
    assert not failed and len(pairs) == len(data["rows"])
    m = evaluate(pairs)
    assert m["false_exact_match_rate"] == 0.0
    # The §6.4 lay term is never linked to a specific disease.
    lay = next(p for g, p in pairs if g.entity_mention == "sốt siêu vi")
    assert lay.mapping_type not in (MappingType.EXACT, MappingType.SYNONYM) and lay.selected_target_uri is None
