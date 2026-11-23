"""Paper metrics: N_con, N_rel, A_align, and the blinded P_supp / R_conf protocol."""

from builders import DENGUE, alignment

from medevolve.domain.enums import AlignmentStatus
from medevolve.evaluation import (
    GoldMention,
    alignment_accuracy,
    alignment_prediction,
    build_review_sample,
    cohen_kappa,
    score_reviews,
)

LC = "MEDE:LC:11111111-1111-4111-8111-111111111111"


def test_alignment_prediction_rules():
    assert alignment_prediction(alignment("m", "EXACT", DENGUE)).value == DENGUE
    assert alignment_prediction(alignment("m", "SYNONYM", LC)).value == "NIL"  # local concept: no MeSH id
    for typed in ("BROADER", "NARROWER", "RELATED", "NIL"):
        assert alignment_prediction(alignment("m", typed, DENGUE if typed != "NIL" else None)).value == "NIL"
    assert alignment_prediction(alignment("m", "AMBIGUOUS")).status == "DEFERRED"
    abstained = alignment("m", "NIL").model_copy(update={"alignment_status": AlignmentStatus.ABSTAINED})
    assert alignment_prediction(abstained).status == "DEFERRED"
    assert alignment_prediction(None).status == "MISSING"
    # A committed answer with a review flag is still a prediction.
    assert alignment_prediction(alignment("m", "NIL", requires_review=True)).status == "PREDICTED"


def test_a_align_counts_deferred_and_missing_as_errors():
    gold = [
        GoldMention(document_version_id="d", mention_id="m1", language="vi", gold=DENGUE),
        GoldMention(document_version_id="d", mention_id="m2", language="vi", gold="NIL"),
        GoldMention(document_version_id="d", mention_id="m3", language="zh", gold=DENGUE),
        GoldMention(document_version_id="d", mention_id="m4", language="zh", gold="NIL"),
    ]
    predictions = {("d", "m1"): alignment("m1", "EXACT", DENGUE), ("d", "m2"): alignment("m2", "NIL"),
                   ("d", "m3"): alignment("m3", "AMBIGUOUS")}
    out = alignment_accuracy(gold, predictions)
    assert out["vi"]["A_align"] == 100.0
    assert out["zh"] == {"n": 2, "A_align": 0.0, "correct": 0, "wrong": 0, "deferred": 1, "missing": 1}
    assert out["all"]["A_align"] == 50.0


def test_review_sample_is_blinded_capped_and_deterministic():
    relations = {cfg: [{"claim_id": f"{cfg}-{i}", "subject": "s", "predicate": "p", "object": "o", "evidence": []}
                       for i in range(n)] for cfg, n in (("full", 3), ("wo_validation", 7))}
    items, key = build_review_sample(relations, n=5, seed="s1")
    assert len(items) == 3 + 5 and set(key.values()) == {"full", "wo_validation"}
    assert all("claim_id" not in i and "config" not in i for i in items)
    assert build_review_sample(relations, n=5, seed="s1") == (items, key)

    adjudicated = [{"item_id": i["item_id"], "supported": key[i["item_id"]] == "full",
                    "unresolved_conflict": key[i["item_id"]] != "full"} for i in items]
    scores = score_reviews(key, adjudicated, reviewer_a=adjudicated, reviewer_b=adjudicated)
    assert scores["full"]["P_supp"] == 100.0 and scores["full"]["R_conf"] == 0.0
    assert scores["wo_validation"] == {"n": 5, "P_supp": 0.0, "R_conf": 100.0, "kappa_supported": 1.0,
                                       "kappa_unresolved_conflict": 1.0}


def test_cohen_kappa():
    assert cohen_kappa([True, False, True, False], [True, False, True, False]) == 1.0
    assert cohen_kappa([True, True, False, False], [True, False, True, False]) == 0.0
