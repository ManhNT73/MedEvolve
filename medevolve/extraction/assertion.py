"""Conservative, versioned VI/ZH risk gates; never rewrites a source assertion.

For model output they block (`check_assertions` raises the first finding). For a draft written by a
human reviewer they only warn (`assertion_findings`): the reviewer's reading of modality, negation and
qualifiers is the decision; the findings are recorded with the correction (decision-log 2026-11-25).
"""
import re

from .errors import ExtractionError


RULE_CODES = ("MODALITY_DROPPED", "NEGATION_SCOPE_UNRESOLVED", "QUALIFIER_DROPPED")


def check_assertions(records, verified, rules):
    findings = assertion_findings(records, verified, rules)
    if findings:
        raise ExtractionError(findings[0]["code"])


def assertion_findings(records, verified, rules):
    """Every rule finding as {"code", "claim_id"}, in check order (deduplicated)."""
    found = []

    def flag(code, claim):
        item = {"code": code, "claim_id": getattr(claim, "claim_candidate_id", None)}
        if item not in found:
            found.append(item)

    evidence = {e.evidence_id: e for e in records.evidence_spans}
    blocks = {b.block_id: b for b in verified.parsed.blocks}
    for claim in records.claims:
        sentences = []
        for link in claim.evidence_links:
            if link.field_path != "predicate":
                continue
            ev = evidence[link.evidence_id]
            block = blocks[ev.block_ids[0]]
            # Table scope is checked structurally and by the semantic checker;
            # text from another row must not become a sentence-wide qualifier.
            if block.table is not None:
                continue
            for match in re.finditer(r"[^。！？!?\n]+(?:[。！？!?]|$)", block.text):
                start, end = block.start_char + match.start(), block.start_char + match.end()
                if start <= ev.start_char and ev.end_char <= end:
                    # Split VI periods without splitting decimal quantities.
                    candidates = re.split(r"(?<=\.)\s+", match[0])
                    sentences.extend(s for s in candidates if not claim.relation_surface or claim.relation_surface in s)
        text = " ".join(sentences).casefold()
        if not text:
            continue
        for language_rules in rules.values():
            cleaned = text
            for pseudo in language_rules["pseudo_negative"]:
                cleaned = cleaned.replace(pseudo.casefold(), "")
            if any(p.casefold() in text for p in language_rules["insufficient"]):
                if claim.modality != "INSUFFICIENT_EVIDENCE" or claim.predicate == "CONTRAINDICATION":
                    flag("MODALITY_DROPPED", claim)
            elif any(p.casefold() in text for p in language_rules["possible"]) and claim.modality == "ASSERTED":
                flag("MODALITY_DROPPED", claim)
            if any(re.search(pattern, cleaned, re.I) for pattern in language_rules["negative"]) and claim.polarity == "POSITIVE" and claim.modality != "INSUFFICIENT_EVIDENCE":
                flag("NEGATION_SCOPE_UNRESOLVED", claim)
            if claim.polarity == "NEGATIVE" and any(p.casefold() in text for p in language_rules["pseudo_negative"]) and not any(re.search(pattern, cleaned, re.I) for pattern in language_rules["negative"]):
                flag("NEGATION_SCOPE_UNRESOLVED", claim)
            for population in language_rules["populations"]:
                if population.casefold() in text and not any(q.type in {"POPULATION", "PREGNANCY"} and population.casefold() in q.surface.casefold() for q in claim.qualifiers):
                    flag("QUALIFIER_DROPPED", claim)
        for numeric in re.findall(r"(?:[<>≤≥]\s*)?\d+(?:[.,]\d+)?\s*(?:mg/kg(?:/ngày)?|mg|µg|μg|毫克|岁|tuổi|%)", text, re.I):
            if not any(numeric in q.surface.casefold() for q in claim.qualifiers):
                flag("QUALIFIER_DROPPED", claim)
    return found
