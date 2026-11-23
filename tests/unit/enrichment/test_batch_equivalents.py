"""Paper §2: NIL alone does not justify a new concept — the current batch is checked for equivalents."""

from builders import DENGUE, ExtractionBuilder, Harness, alignment, by_action, one

from medevolve.domain.enums import ReasonCode, UpdateAction
from medevolve.enrichment import EnrichmentService


def _doc(run_id, doc_version, mention_id, surface, entity_type="DISEASE_OR_SYNDROME"):
    ext = ExtractionBuilder(run_id=run_id, doc_version=doc_version, chunk=f"ch_{run_id}")
    ext.mention(mention_id, surface, entity_type, context=f"Bài {run_id} nhắc tới {surface}.")
    return ext.build()


def _service(h: Harness) -> EnrichmentService:
    return h.service()


def test_nil_surface_linked_elsewhere_in_the_batch_goes_to_review_whatever_the_order():
    h = Harness()
    nil_first = (_doc("ext_1", "dv_1", "m1", "sốt xuất huyết"), [alignment("m1", "NIL", run_id="a1")])
    exact_later = (_doc("ext_2", "dv_2", "m2", "Sốt Xuất Huyết"), [alignment("m2", "EXACT", DENGUE, run_id="a2")])
    first, second = _service(h).propose_batch([nil_first, exact_later])
    review = one(first, UpdateAction.HUMAN_REVIEW)
    assert ReasonCode.POSSIBLE_EQUIVALENT_IN_BATCH in review.decision_trace.reason_codes
    assert review.payload["existing_entity_ref"] == {"kind": "MESH_RECORD", "id": DENGUE}
    assert review.payload["candidate_change"]["action"] == "CREATE_PROVISIONAL"
    assert not by_action(first, UpdateAction.CREATE_PROVISIONAL)
    assert by_action(second, UpdateAction.ENRICH_LEXICAL) or by_action(second, UpdateAction.ATTACH_EVIDENCE)


def test_same_label_proposed_with_two_entity_types_is_not_created_twice():
    h = Harness()
    a = (_doc("ext_1", "dv_1", "m1", "bệnh lạ", "DISEASE_OR_SYNDROME"), [alignment("m1", "NIL", run_id="a1")])
    b = (_doc("ext_2", "dv_2", "m2", "bệnh lạ", "SYMPTOM_OR_SIGN"), [alignment("m2", "NIL", run_id="a2")])
    results = _service(h).propose_batch([a, b])
    assert [p.action for r in results for p in r.proposals] == [UpdateAction.HUMAN_REVIEW, UpdateAction.HUMAN_REVIEW]


def test_same_label_same_type_across_the_batch_is_one_create_and_a_duplicate():
    h = Harness()
    a = (_doc("ext_1", "dv_1", "m1", "bệnh lạ"), [alignment("m1", "NIL", run_id="a1")])
    b = (_doc("ext_2", "dv_2", "m2", "Bệnh  lạ"), [alignment("m2", "NIL", run_id="a2")])
    first, second = _service(h).propose_batch([a, b])
    create = one(first, UpdateAction.CREATE_PROVISIONAL)
    dup = one(second, UpdateAction.NO_OP)
    assert dup.payload["duplicate_of_proposal_id"] == create.proposal_id
