"""Paper ablation "w/o alignment (lexical matching)": Module 3 replaced by exact string matching.

Same `AlignmentService`, same contracts and invariants (`enforce_invariants` still runs), only:

* retrieval = `exact_alias` (normalized surface == a MeSH entry term, an accepted local alias or a
  local concept label); no fuzzy lexical, no embedding candidates;
* adjudication = no ontology reasoning: one matched concept -> EXACT, several -> AMBIGUOUS, none ->
  NIL. Where the surface sits in MeSH (a term of a narrower/related concept) is ignored, which is
  exactly what the ablation removes.

It is a baseline for experiments, not an alternative production policy.
"""

from __future__ import annotations

from typing import Any

from medevolve.alignment.adjudication import Adjudication, Judgement, surface_matches
from medevolve.alignment.config import AlignmentPolicyConfig
from medevolve.alignment.inputs import AlignmentRequest
from medevolve.alignment.retrieval import Candidate, CandidateIndex
from medevolve.domain.enums import AdjudicationCertainty, CandidateRelation, MappingType


class LexicalMatchAdjudicator:
    name = "lexical-matching-ablation"

    def identity(self) -> dict[str, Any]:
        return {"name": self.name, "version": 1}

    def adjudicate(
        self, request: AlignmentRequest, candidates: list[Candidate], index: CandidateIndex, *, cross_lingual: bool
    ) -> Adjudication:
        matched = sorted({c.target_uri for c in candidates if surface_matches(c)})
        judgements = {u: Judgement(CandidateRelation.EXACT, AdjudicationCertainty.LOW) for u in matched}
        if len(matched) == 1:
            return Adjudication(MappingType.EXACT, matched[0], judgements,
                                "Exact normalized-string match (lexical ablation).", self.name,
                                reason_codes=["LEXICAL_EXACT_MATCH"])
        if len(matched) > 1:
            return Adjudication(MappingType.AMBIGUOUS, None, judgements,
                                "Several concepts share this exact string (lexical ablation).", self.name,
                                requires_review=True, reason_codes=["LEXICAL_MULTIPLE_MATCHES"])
        return Adjudication(MappingType.NIL, None, {}, "No exact string match (lexical ablation).", self.name,
                            reason_codes=["LEXICAL_NO_MATCH"])


def lexical_matching_config(base: AlignmentPolicyConfig | None = None) -> AlignmentPolicyConfig:
    """`base` with retrieval restricted to exact/alias matching and a distinct policy version."""
    data = (base or AlignmentPolicyConfig()).model_dump(mode="json")
    data["retrieval"]["methods"] = ["exact_alias"]
    data["retrieval"]["embedding"]["enabled"] = False
    data["adjudication"]["kind"] = "rule"
    data["policy_name"] = "lexical-matching-ablation"
    data["policy_version"] = f"{data['policy_version']}+lexical-ablation"
    return AlignmentPolicyConfig.model_validate(data)
