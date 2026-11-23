"""In-memory implementations of the ports, for tests and for running Module 4
before modules 1–3 / the databases exist.

KG snapshot fixture format (JSON):

{
  "revision": 45,
  "mesh_snapshot_id": "mesh-2026-snapshot-A",
  "mesh_records": [{"mesh_uri": "mesh:X", "terms": [{"label": "Dengue", "lang": "en"}]}],
  "local_concepts": [{"local_concept_id": "MEDE:LC:<uuid>", "preferred_label": "...", "language": "vi",
                      "status": "PROVISIONAL"}],
  "lexical_terms": [{"term_id": "lt_1", "surface": "...", "lang": "vi", "term_type": "SYNONYM",
                     "denotes": ["mesh:X"], "evidence_ids": ["ev_1"]}],
  "descriptions": [{"description_id": "d_1", "target": "mesh:X", "text": "...", "lang": "vi",
                    "description_type": "GENERAL", "evidence_ids": ["ev_1"]}],
  "claims": [{"claim_id": "c_1", "subject": "mesh:X", "predicate": "HAS_SYMPTOM", "object": "mesh:Y",
              "polarity": "POSITIVE", "qualifiers": {}, "evidence_ids": ["ev_1"]}]
}
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from medevolve.domain.enums import DEDUP_BLOCKING_STATUSES, Language, Polarity
from medevolve.domain.hashing import event_id_for
from medevolve.domain.normalization import description_content_hash, normalize_surface, qualifiers_hash
from medevolve.domain.ports import ClaimView, DescriptionView, LexicalTermView, LocalConceptView
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref, concept_ref_from_uri


class InMemoryKGSnapshot:
    def __init__(self, data: dict[str, Any]):
        self._revision = int(data["revision"])
        self._mesh_snapshot_id = str(data["mesh_snapshot_id"])

        self._concepts: set[Ref] = set()
        self._official_terms: set[tuple[Ref, str, Language]] = set()
        for rec in data.get("mesh_records", []):
            ref = concept_ref_from_uri(rec["mesh_uri"])
            self._concepts.add(ref)
            for term in rec.get("terms", []):
                self._official_terms.add((ref, normalize_surface(term["label"]), Language(term["lang"])))

        self._local_by_label: dict[tuple[str, Language], list[LocalConceptView]] = defaultdict(list)
        for lc in data.get("local_concepts", []):
            view = LocalConceptView(
                local_concept_id=lc["local_concept_id"],
                label_norm=normalize_surface(lc["preferred_label"]),
                language=Language(lc["language"]),
                status=lc.get("status", "PROVISIONAL"),
            )
            self._concepts.add(concept_ref_from_uri(view.local_concept_id))
            self._local_by_label[(view.label_norm, view.language)].append(view)

        self._terms: dict[tuple[str, Language], list[LexicalTermView]] = defaultdict(list)
        for t in data.get("lexical_terms", []):
            view = LexicalTermView(
                term_id=t["term_id"],
                surface_norm=normalize_surface(t["surface"]),
                language=Language(t["lang"]),
                term_type=t.get("term_type", "SYNONYM"),
                denotes=tuple(concept_ref_from_uri(u) for u in t.get("denotes", [])),
                evidence_ids=frozenset(t.get("evidence_ids", [])),
            )
            self._terms[(view.surface_norm, view.language)].append(view)

        self._descriptions: dict[tuple[Ref, Language], list[DescriptionView]] = defaultdict(list)
        for d in data.get("descriptions", []):
            target = concept_ref_from_uri(d["target"])
            view = DescriptionView(
                description_id=d["description_id"],
                target_ref=target,
                language=Language(d["lang"]),
                description_type=d.get("description_type", "GENERAL"),
                content_hash=description_content_hash(d["text"]),
                evidence_ids=frozenset(d.get("evidence_ids", [])),
            )
            self._descriptions[(target, view.language)].append(view)

        self._claims: dict[tuple[Ref, str, Ref], list[ClaimView]] = defaultdict(list)
        for c in data.get("claims", []):
            view = ClaimView(
                claim_id=c["claim_id"],
                subject_ref=concept_ref_from_uri(c["subject"]),
                predicate=c["predicate"],
                object_ref=concept_ref_from_uri(c["object"]),
                polarity=Polarity(c.get("polarity", "POSITIVE")),
                qualifiers_hash=qualifiers_hash(c.get("qualifiers", {})),
                evidence_ids=frozenset(c.get("evidence_ids", [])),
            )
            self._claims[(view.subject_ref, view.predicate, view.object_ref)].append(view)

    @classmethod
    def from_json_file(cls, path: str | Path) -> InMemoryKGSnapshot:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def mesh_snapshot_id(self) -> str:
        return self._mesh_snapshot_id

    def concept_exists(self, ref: Ref) -> bool:
        return ref in self._concepts

    def official_term_exists(self, mesh_ref: Ref, surface_norm: str, language: Language) -> bool:
        return (mesh_ref, surface_norm, language) in self._official_terms

    def find_lexical_terms(self, surface_norm: str, language: Language) -> list[LexicalTermView]:
        return list(self._terms.get((surface_norm, language), []))

    def find_descriptions(self, target_ref: Ref, language: Language) -> list[DescriptionView]:
        return list(self._descriptions.get((target_ref, language), []))

    def find_claims(self, subject_ref: Ref, predicate: str, object_ref: Ref) -> list[ClaimView]:
        return list(self._claims.get((subject_ref, predicate, object_ref), []))

    def find_local_concepts_by_label(self, label_norm: str, language: Language) -> list[LocalConceptView]:
        return list(self._local_by_label.get((label_norm, language), []))


class InMemoryProposalLedger:
    """Mirrors the `update_proposals` table: UNIQUE(idempotency_key) (§10.6)."""

    def __init__(self) -> None:
        self._by_idem: dict[str, UpdateProposal] = {}

    def __len__(self) -> int:
        return len(self._by_idem)

    def all(self) -> list[UpdateProposal]:
        return list(self._by_idem.values())

    def get_by_idempotency_key(self, idempotency_key: str) -> UpdateProposal | None:
        return self._by_idem.get(idempotency_key)

    def find_by_decision_key(self, decision_key: str) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if p.decision_key == decision_key]

    def find_open_by_dedup_key(self, dedup_key: str) -> UpdateProposal | None:
        for p in self._by_idem.values():
            if p.dedup_key == dedup_key and p.mutates_kg and p.status in DEDUP_BLOCKING_STATUSES:
                return p
        return None

    def find_by_subject(self, subject_ref: Ref) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if p.subject_ref == subject_ref]

    def upsert(self, proposal: UpdateProposal) -> tuple[UpdateProposal, bool]:
        existing = self._by_idem.get(proposal.idempotency_key)
        if existing is not None:
            return existing, False
        self._by_idem[proposal.idempotency_key] = proposal
        return proposal, True

    def set_status(self, proposal_id: str, status) -> UpdateProposal:
        """Test helper standing in for Module 5/6 status transitions."""
        for key, p in self._by_idem.items():
            if p.proposal_id == proposal_id:
                updated = p.model_copy(update={"status": status})
                self._by_idem[key] = updated
                return updated
        raise KeyError(proposal_id)


class InMemoryOutbox:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._ids: set[str] = set()

    def enqueue(self, event_type: str, aggregate_id: str, payload: dict) -> bool:
        event_id = payload.get("event_id") or event_id_for(event_type, aggregate_id)
        if event_id in self._ids:
            return False
        self._ids.add(event_id)
        self.events.append({"event_type": event_type, "aggregate_id": aggregate_id, "payload": payload})
        return True
