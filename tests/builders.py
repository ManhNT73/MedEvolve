"""Test builders standing in for modules 1–3 outputs.

IDs like `mesh:PLACEHOLDER_*` are placeholders (spec convention), not real MeSH IDs.
Texts are fixture data, not verified medical statements.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any

from medevolve.domain.enums import MappingType
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment import EnrichmentPolicyConfig, EnrichmentService
from medevolve.persistence.memory import InMemoryKGSnapshot, InMemoryOutbox, InMemoryProposalLedger

MESH_SNAPSHOT = "mesh-test-snapshot"
KG_REVISION = 45
DENGUE = "mesh:PLACEHOLDER_DENGUE"
FEVER = "mesh:PLACEHOLDER_FEVER"
VIRUS_DISEASES = "mesh:PLACEHOLDER_VIRUS_DISEASES"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


BASE_KG: dict[str, Any] = {
    "revision": KG_REVISION,
    "mesh_snapshot_id": MESH_SNAPSHOT,
    "mesh_records": [
        {"mesh_uri": DENGUE, "terms": [{"label": "Dengue", "lang": "en"}]},
        {"mesh_uri": FEVER, "terms": [{"label": "Fever", "lang": "en"}]},
        {"mesh_uri": VIRUS_DISEASES, "terms": [{"label": "Virus Diseases", "lang": "en"}]},
    ],
    "local_concepts": [],
    "lexical_terms": [],
    "descriptions": [],
    "claims": [],
}


def kg_snapshot(**sections: Any) -> InMemoryKGSnapshot:
    data = copy.deepcopy(BASE_KG)
    for key, value in sections.items():
        if key in ("revision", "mesh_snapshot_id"):
            data[key] = value
        else:
            data[key] = data.get(key, []) + list(value)
    return InMemoryKGSnapshot(data)


class ExtractionBuilder:
    def __init__(self, run_id: str = "ext_001", language: str = "vi", doc_version: str = "dv_001", chunk: str = "chunk_001"):
        self.run_id, self.language, self.doc_version, self.chunk = run_id, language, doc_version, chunk
        self.mentions: list[dict] = []
        self.descriptions: list[dict] = []
        self.claims: list[dict] = []
        self.spans: list[dict] = []
        self._offset = 0

    def evidence(self, evidence_id: str, text: str, stance: str = "SUPPORTS") -> str:
        start = self._offset
        self._offset += len(text) + 1
        self.spans.append(
            {
                "evidence_id": evidence_id,
                "chunk_id": self.chunk,
                "start_char": start,
                "end_char": start + len(text),
                "text_hash": sha(text),
                "stance": stance,
            }
        )
        return evidence_id

    def mention(self, mention_id: str, surface: str, entity_type: str = "DISEASE_OR_SYNDROME", **extra: Any) -> str:
        ev = self.evidence(f"ev_{mention_id}", f"context for {surface}")
        self.mentions.append(
            {
                "mention_id": mention_id,
                "surface": surface,
                "entity_type": entity_type,
                "start_char": 0,
                "end_char": len(surface),
                "evidence_id": ev,
                **extra,
            }
        )
        return mention_id

    def description(self, desc_id: str, mention_id: str, text: str, evidence_ids: list[str] | None = None) -> str:
        if evidence_ids is None:
            evidence_ids = [self.evidence(f"ev_{desc_id}", text)]
        self.descriptions.append(
            {
                "description_candidate_id": desc_id,
                "subject_mention_id": mention_id,
                "text": text,
                "language": self.language,
                "evidence_ids": evidence_ids,
            }
        )
        return desc_id

    def claim(
        self,
        claim_id: str,
        subject: str,
        predicate: str,
        obj: str,
        *,
        polarity: str = "POSITIVE",
        qualifiers: dict | None = None,
        evidence_ids: list[str] | None = None,
        **extra: Any,
    ) -> str:
        if evidence_ids is None:
            evidence_ids = [self.evidence(f"ev_{claim_id}", f"{subject} {predicate} {obj}")]
        self.claims.append(
            {
                "claim_candidate_id": claim_id,
                "subject_mention_id": subject,
                "predicate": predicate,
                "object_mention_id": obj,
                "polarity": polarity,
                "qualifiers": qualifiers or {},
                "evidence_ids": evidence_ids,
                **extra,
            }
        )
        return claim_id

    def build(self) -> ExtractionResult:
        return ExtractionResult.model_validate(
            {
                "schema_version": "1.0",
                "extraction_run_id": self.run_id,
                "document_version_id": self.doc_version,
                "chunk_id": self.chunk,
                "language": self.language,
                "mentions": self.mentions,
                "descriptions": self.descriptions,
                "claims": self.claims,
                "evidence_spans": self.spans,
                "model_metadata": {"model_id": "stub", "prompt_version": "extraction-v1", "schema_version": "1.0"},
            }
        )


def alignment(
    mention_id: str,
    mapping_type: MappingType | str,
    target: str | None = None,
    *,
    candidates: list[dict] | None = None,
    score: float = 0.9,
    requires_review: bool = False,
    kg_revision: int = KG_REVISION,
    mesh_snapshot_id: str = MESH_SNAPSHOT,
    run_id: str | None = None,
) -> AlignmentResult:
    mapping_type = MappingType(mapping_type)
    if candidates is None:
        candidates = []
        if target is not None:
            relation = mapping_type.value if mapping_type.value in {"EXACT", "SYNONYM", "BROADER", "NARROWER", "RELATED"} else "UNKNOWN"
            candidates.append({"target_uri": target, "retrieval_score": score, "semantic_relation": relation, "method": "hybrid"})
    return AlignmentResult.model_validate(
        {
            "schema_version": "1.0",
            "alignment_run_id": run_id or f"align_{mention_id}",
            "mention_id": mention_id,
            "mesh_snapshot_id": mesh_snapshot_id,
            "kg_revision": kg_revision,
            "mapping_type": mapping_type,
            "selected_target_uri": target if mapping_type is not MappingType.NIL else None,
            "candidates": candidates,
            "requires_review": requires_review,
            "explanation": "fixture",
            "retrieval_methods": ["exact_alias", "lexical", "embedding"],
        }
    )


class Harness:
    """Service + in-memory ledger/outbox; `kg` can be swapped to simulate new revisions."""

    def __init__(self, kg: InMemoryKGSnapshot | None = None, config: EnrichmentPolicyConfig | None = None):
        self.ledger = InMemoryProposalLedger()
        self.outbox = InMemoryOutbox()
        self.config = config
        self.kg = kg or kg_snapshot()

    def service(self) -> EnrichmentService:
        return EnrichmentService(self.kg, self.ledger, self.outbox, config=self.config)

    def run(self, extraction: ExtractionResult, alignments: list[AlignmentResult]):
        return self.service().propose(extraction, alignments)


def by_action(result, action) -> list:
    return [p for p in result.proposals if p.action == action]


def one(result, action):
    found = by_action(result, action)
    assert len(found) == 1, f"expected one {action}, got {[p.action for p in result.proposals]}"
    return found[0]
