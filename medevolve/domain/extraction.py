"""Reading Module 2 `ExtractionResult` 2.0 the way modules 4–5 need it.

2.0 moves stance from the evidence span to the record-evidence link (`EvidenceLink`), keeps
qualifiers as a list with `applies_to`, and adds modality / statement kind / source context to
claims. These helpers derive, without losing any of that, what the decision and validation code
reads: which evidence a record cites, the stance of each cited span, and the term type of a mention.
"""

from __future__ import annotations

from collections.abc import Iterable

from medevolve.domain.enums import Stance
from medevolve.domain.schemas import ClaimCandidate, DescriptionCandidate, EvidenceLink, ExtractionResult

_STANCE_ORDER = {Stance.REFUTES: 0, Stance.SUPPORTS: 1, Stance.CONTEXT_ONLY: 2}


def link_stances(links: Iterable[EvidenceLink]) -> dict[str, Stance]:
    """Stance of each cited span towards the record. One REFUTES link makes the span refuting."""
    out: dict[str, Stance] = {}
    for link in links:
        stance = Stance(link.stance)
        prev = out.get(link.evidence_id)
        if prev is None or _STANCE_ORDER[stance] < _STANCE_ORDER[prev]:
            out[link.evidence_id] = stance
    return dict(sorted(out.items()))


def description_evidence(desc: DescriptionCandidate) -> list[str]:
    return sorted({link.evidence_id for link in desc.evidence_links})


def claim_evidence(claim: ClaimCandidate) -> list[str]:
    """Every span the claim cites: evidence links plus the evidence of each qualifier."""
    ids = {link.evidence_id for link in claim.evidence_links}
    for qualifier in claim.qualifiers:
        ids.update(qualifier.evidence_ids)
    return sorted(ids)


def claim_stances(claim: ClaimCandidate) -> dict[str, Stance]:
    stances = link_stances(claim.evidence_links)
    for qualifier in claim.qualifiers:
        for evidence_id in qualifier.evidence_ids:
            stances.setdefault(evidence_id, Stance.CONTEXT_ONLY)
    return dict(sorted(stances.items()))


def has_direct_support(stances: dict[str, Stance]) -> bool:
    """At least one cited span supports or refutes the record; context alone is not evidence."""
    return any(s in (Stance.SUPPORTS, Stance.REFUTES) for s in stances.values())


def mention_term_types(result: ExtractionResult) -> dict[str, str]:
    """A mention that Module 2 links as ABBREVIATION_OF another mention is an abbreviation term."""
    return {link.from_mention_id: "ABBREVIATION" for link in result.mention_links if link.link_type == "ABBREVIATION_OF"}
