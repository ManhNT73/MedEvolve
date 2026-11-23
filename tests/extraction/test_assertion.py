from types import SimpleNamespace as N

import pytest

from medevolve.extraction.assertion import check_assertions
from medevolve.extraction.config import load_profile
from medevolve.extraction.errors import ExtractionError


@pytest.mark.parametrize("text,polarity,modality,qualifiers,code", [
    ("Thuốc A không gây triệu chứng B.", "POSITIVE", "ASSERTED", [], "NEGATION_SCOPE_UNRESOLVED"),
    ("Thuốc A không gây triệu chứng B.", "NEGATIVE", "ASSERTED", [], None),
    ("Bệnh A không chỉ gây triệu chứng B.", "POSITIVE", "ASSERTED", [], None),
    ("疾病甲不仅伴随症状乙。", "NEGATIVE", "ASSERTED", [], "NEGATION_SCOPE_UNRESOLVED"),
    ("疾病甲不能排除伴随症状乙。", "POSITIVE", "ASSERTED", [], "MODALITY_DROPPED"),
    ("疾病甲不能排除伴随症状乙。", "POSITIVE", "POSSIBLE", [], None),
    ("尚无证据药物甲治疗疾病乙。", "POSITIVE", "ASSERTED", [], "MODALITY_DROPPED"),
    ("尚无证据药物甲治疗疾病乙。", "POSITIVE", "INSUFFICIENT_EVIDENCE", [], None),
    ("Thuốc A dùng ở trẻ em từ 5 tuổi với liều 10 mg.", "POSITIVE", "ASSERTED", [N(type="POPULATION",surface="trẻ em")], "QUALIFIER_DROPPED"),
    ("Thuốc A dùng ở trẻ em từ 5 tuổi với liều 10 mg.", "POSITIVE", "ASSERTED", [N(type="POPULATION",surface="trẻ em"),N(type="AGE",surface="5 tuổi"),N(type="DOSE",surface="10 mg")], None),
])
def test_assertion_scope_and_qualifier_risks(text, polarity, modality, qualifiers, code):
    evidence = N(evidence_id="ev", block_ids=["block"], start_char=0, end_char=len(text))
    claim = N(predicate="TREATMENT_CONTEXT", relation_surface=None, polarity=polarity, modality=modality, qualifiers=qualifiers, evidence_links=[N(evidence_id="ev",field_path="predicate")])
    records = N(evidence_spans=[evidence], claims=[claim])
    verified = N(parsed=N(blocks=[N(block_id="block",table=None,start_char=0,text=text)]))
    if code:
        with pytest.raises(ExtractionError, match=code):
            check_assertions(records, verified, load_profile().rules)
    else:
        check_assertions(records, verified, load_profile().rules)
