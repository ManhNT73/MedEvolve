"""In-memory implementations of the ports, for tests and for running modules 4–5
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
              "polarity": "POSITIVE", "qualifiers": {}, "evidence_ids": ["ev_1"], "lang": "vi"}],
  # optional:
  "concept_relations": [{"source": "MEDE:LC:<uuid>", "relation": "NARROWER", "target": "mesh:X",
                         "evidence_ids": ["ev_1"]}],
  "redirects": [{"from": "MEDE:LC:<retired>", "to": "MEDE:LC:<survivor>"}]
}
"""

from __future__ import annotations

import bisect
import copy
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from medevolve.domain.enums import (
    DEDUP_BLOCKING_STATUSES,
    Language,
    Polarity,
    ProposalStatus,
    RefKind,
    ReviewTaskStatus,
    UpdateAction,
)
from medevolve.domain.errors import ConcurrentStatusChange
from medevolve.domain.evolution import UpdateEvent, UpdateKind
from medevolve.domain.hashing import event_id_for, sha256_hex
from medevolve.domain.normalization import description_content_hash, normalize_surface, qualifiers_hash
from medevolve.domain.ports import (
    ClaimView,
    ConceptRelationView,
    DescriptionView,
    DocumentTextView,
    DocumentVersionView,
    InformationObjectView,
    LexicalTermView,
    LocalConceptView,
    SourceView,
    VersionStatus,
)
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref, concept_ref_from_uri
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.domain.validation import AuditEntry, ReviewTask, ValidationResult

if TYPE_CHECKING:
    from medevolve.alignment.records import AlignmentRunRecord


@dataclass(frozen=True)
class OfficialIndex:
    """What a KG reader derives from the official MeSH layer: the records and their (normalized) terms.

    Built once per official layer and shared between snapshots of different revisions: with SCRs it
    is ~350k records and ~860k terms, too many to rebuild after every accepted action.
    """

    concepts: frozenset[Ref]
    terms: frozenset[tuple[Ref, str, Language]]

    @classmethod
    def from_mesh_records(cls, mesh_records: list[dict[str, Any]]) -> OfficialIndex:
        concepts: set[Ref] = set()
        terms: set[tuple[Ref, str, Language]] = set()
        for rec in mesh_records:
            ref = concept_ref_from_uri(rec["mesh_uri"])
            concepts.add(ref)
            for term in rec.get("terms", []):
                terms.add((ref, normalize_surface(term["label"]), Language(term["lang"])))
        return cls(frozenset(concepts), frozenset(terms))


def _concept_view(lc: dict[str, Any]) -> tuple[LocalConceptView, Ref]:
    view = LocalConceptView(
        local_concept_id=lc["local_concept_id"],
        label_norm=normalize_surface(lc["preferred_label"]),
        language=Language(lc["language"]),
        status=lc.get("status", "PROVISIONAL"),
        preferred_label=lc["preferred_label"],
        entity_type=lc.get("entity_type"),
    )
    return view, concept_ref_from_uri(view.local_concept_id)


def _description_view(d: dict[str, Any]) -> tuple[Ref, DescriptionView, Ref, InformationObjectView]:
    target = concept_ref_from_uri(d["target"])
    view = DescriptionView(
        description_id=d["description_id"],
        target_ref=target,
        language=Language(d["lang"]),
        description_type=d.get("description_type", "GENERAL"),
        content_hash=description_content_hash(d["text"]),
        evidence_ids=frozenset(d.get("evidence_ids", [])),
    )
    ref = Ref(kind=RefKind.DESCRIPTION, id=view.description_id)
    return target, view, ref, InformationObjectView(ref, "DESCRIPTION", view.language, (target,))


def _term_view(t: dict[str, Any]) -> LexicalTermView:
    return LexicalTermView(
        term_id=t["term_id"],
        surface_norm=normalize_surface(t["surface"]),
        language=Language(t["lang"]),
        term_type=t.get("term_type", "SYNONYM"),
        denotes=tuple(concept_ref_from_uri(u) for u in t.get("denotes", [])),
        evidence_ids=frozenset(t.get("evidence_ids", [])),
    )


def _relation_view(r: dict[str, Any]) -> ConceptRelationView:
    return ConceptRelationView(
        source_ref=concept_ref_from_uri(r["source"]),
        relation=r["relation"],
        target_ref=concept_ref_from_uri(r["target"]),
        evidence_ids=frozenset(r.get("evidence_ids", [])),
    )


def _defaultdict_copy(index: dict[Any, list[Any]]) -> defaultdict[Any, list[Any]]:
    return defaultdict(list, index)


def _claim_view(c: dict[str, Any]) -> tuple[ClaimView, Ref, InformationObjectView]:
    view = ClaimView(
        claim_id=c["claim_id"],
        subject_ref=concept_ref_from_uri(c["subject"]),
        predicate=c["predicate"],
        object_ref=concept_ref_from_uri(c["object"]),
        polarity=Polarity(c.get("polarity", "POSITIVE")),
        qualifiers_hash=qualifiers_hash(c.get("qualifiers", {})),
        evidence_ids=frozenset(c.get("evidence_ids", [])),
        modality=c.get("modality", "ASSERTED"),
        language=Language(c["lang"]) if c.get("lang") else None,
    )
    ref = Ref(kind=RefKind.MEDICAL_CLAIM, id=view.claim_id)
    return view, ref, InformationObjectView(ref, "CLAIM", view.language, (view.subject_ref, view.object_ref))


class InMemoryKGSnapshot:
    def __init__(self, data: dict[str, Any], *, official: OfficialIndex | None = None,
                 memo: dict[int, tuple[Any, Any]] | None = None):
        """`official` replaces `data["mesh_records"]` (a prebuilt index of the same official layer).

        `memo` (graph projection): views derived from an item are reused while the item object is
        the same one (items of unchanged frozen entries are shared between snapshots)."""

        def cached(item: dict[str, Any], build: Any) -> Any:
            if memo is None:
                return build()
            hit = memo.get(id(item))
            if hit is not None and hit[0] is item:
                return hit[1]
            value = build()
            memo[id(item)] = (item, value)
            return value

        self._revision = int(data["revision"])
        self._mesh_snapshot_id = str(data["mesh_snapshot_id"])

        self._official = official or OfficialIndex.from_mesh_records(data.get("mesh_records", []))
        self._concepts: set[Ref] = set()  # local concepts; MeSH records are in `_official`

        self._local_by_label: dict[tuple[str, Language], list[LocalConceptView]] = defaultdict(list)
        self._local_by_id: dict[str, LocalConceptView] = {}
        for lc in data.get("local_concepts", []):
            view, ref = cached(lc, lambda lc=lc: _concept_view(lc))
            self._concepts.add(ref)
            self._local_by_label[(view.label_norm, view.language)].append(view)
            self._local_by_id[view.local_concept_id] = view

        self._terms: dict[tuple[str, Language], list[LexicalTermView]] = defaultdict(list)
        self._term_by_id: dict[str, LexicalTermView] = {}
        for t in data.get("lexical_terms", []):
            view = _term_view(t)
            self._terms[(view.surface_norm, view.language)].append(view)
            self._term_by_id[view.term_id] = view

        self._descriptions: dict[tuple[Ref, Language], list[DescriptionView]] = defaultdict(list)
        self._description_by_id: dict[str, DescriptionView] = {}
        description_info: dict[str, tuple[Ref, InformationObjectView]] = {}
        for d in data.get("descriptions", []):
            target, view, ref, info = cached(d, lambda d=d: _description_view(d))
            self._descriptions[(target, view.language)].append(view)
            self._description_by_id[view.description_id] = view
            description_info[view.description_id] = (ref, info)

        # Information objects (local-layer-design.md §2): alias, description, claim.
        self._info: dict[Ref, InformationObjectView] = {}
        for terms in self._terms.values():
            for tv in terms:
                ref = Ref(kind=RefKind.LEXICAL_TERM, id=tv.term_id)
                self._info[ref] = InformationObjectView(ref, "ALIAS", tv.language, tv.denotes)
        for descriptions in self._descriptions.values():  # same order as before: grouped by (target, language)
            for dv in descriptions:
                ref, info = description_info[dv.description_id]
                self._info[ref] = info
        claim_views = [cached(c, lambda c=c: _claim_view(c)) for c in data.get("claims", [])]
        self._entities: set[Ref] = set(self._info)
        self._entities.update(ref for _, ref, _ in claim_views)

        self._claims: dict[tuple[Ref, str, Ref], list[ClaimView]] = defaultdict(list)
        self._claim_by_id: dict[str, ClaimView] = {}
        for view, ref, info in claim_views:
            self._claims[(view.subject_ref, view.predicate, view.object_ref)].append(view)
            self._claim_by_id[view.claim_id] = view
            self._info[ref] = info

        self._relations: dict[Ref, list[ConceptRelationView]] = defaultdict(list)
        for r in data.get("concept_relations", []):
            rel = _relation_view(r)
            self._relations[rel.source_ref].append(rel)

        # MERGE_LOCAL redirects: retired local concept -> the concept it was merged into.
        self._redirects: dict[Ref, Ref] = {
            concept_ref_from_uri(r["from"]): concept_ref_from_uri(r["to"]) for r in data.get("redirects", [])
        }

    # ---------------------------------------------- incremental (graph projection)

    def patched(
        self,
        *,
        revision: int,
        concepts: dict[str, dict[str, Any] | None],
        terms: dict[str, dict[str, Any] | None],
        descriptions: dict[str, dict[str, Any] | None],
        claims: dict[str, dict[str, Any] | None],
        relations: dict[Ref, list[dict[str, Any]]],
        redirects: dict[str, str | None],
        memo: dict[int, tuple[Any, Any]] | None = None,
    ) -> InMemoryKGSnapshot:
        """A new snapshot = this one with the given fixture items replaced (None = no longer shown).

        For snapshots built from `GraphState.to_fixture` (items sorted by id, relations by edge key):
        each bucket keeps that order, so the result equals a snapshot built from the new fixture
        (`index_state`). `relations` replaces whole buckets (all relations of a source, in edge-key
        order). This snapshot is not modified; unchanged buckets are shared."""
        new = copy.copy(self)
        new._revision = revision

        def cached(item: dict[str, Any], build: Any) -> Any:
            if memo is None:
                return build()
            hit = memo.get(id(item))
            if hit is not None and hit[0] is item:
                return hit[1]
            value = build()
            memo[id(item)] = (item, value)
            return value

        def remove(index: dict[Any, list[Any]], bucket: Any, keep: Any) -> None:
            rest = [v for v in index.get(bucket, ()) if keep(v)]
            if rest:
                index[bucket] = rest
            else:
                index.pop(bucket, None)

        def insert(index: dict[Any, list[Any]], bucket: Any, view: Any, key: Any) -> None:
            items = list(index.get(bucket, ()))
            bisect.insort(items, view, key=key)
            index[bucket] = items

        info_changed = bool(terms or descriptions or claims)
        if info_changed:
            new._info, new._entities = dict(self._info), set(self._entities)
        if concepts:
            new._concepts, new._local_by_label, new._local_by_id = (
                set(self._concepts), _defaultdict_copy(self._local_by_label), dict(self._local_by_id))
            for cid, item in concepts.items():
                old = new._local_by_id.pop(cid, None)
                if old is not None:
                    new._concepts.discard(concept_ref_from_uri(cid))
                    remove(new._local_by_label, (old.label_norm, old.language), lambda v, cid=cid: v.local_concept_id != cid)
                if item is not None:
                    view, ref = cached(item, lambda item=item: _concept_view(item))
                    new._concepts.add(ref)
                    insert(new._local_by_label, (view.label_norm, view.language), view, lambda v: v.local_concept_id)
                    new._local_by_id[view.local_concept_id] = view
        if terms:
            new._terms, new._term_by_id = _defaultdict_copy(self._terms), dict(self._term_by_id)
            for tid, item in terms.items():
                ref = Ref(kind=RefKind.LEXICAL_TERM, id=tid)
                old = new._term_by_id.pop(tid, None)
                if old is not None:
                    remove(new._terms, (old.surface_norm, old.language), lambda v, tid=tid: v.term_id != tid)
                    new._info.pop(ref, None)
                    new._entities.discard(ref)
                if item is not None:
                    view = _term_view(item)
                    insert(new._terms, (view.surface_norm, view.language), view, lambda v: v.term_id)
                    new._term_by_id[tid] = view
                    new._info[ref] = InformationObjectView(ref, "ALIAS", view.language, view.denotes)
                    new._entities.add(ref)
        if descriptions:
            new._descriptions, new._description_by_id = (
                _defaultdict_copy(self._descriptions), dict(self._description_by_id))
            for did, item in descriptions.items():
                ref = Ref(kind=RefKind.DESCRIPTION, id=did)
                old = new._description_by_id.pop(did, None)
                if old is not None:
                    remove(new._descriptions, (old.target_ref, old.language), lambda v, did=did: v.description_id != did)
                    new._info.pop(ref, None)
                    new._entities.discard(ref)
                if item is not None:
                    target, view, ref, info = cached(item, lambda item=item: _description_view(item))
                    insert(new._descriptions, (target, view.language), view, lambda v: v.description_id)
                    new._description_by_id[did] = view
                    new._info[ref] = info
                    new._entities.add(ref)
        if claims:
            new._claims, new._claim_by_id = _defaultdict_copy(self._claims), dict(self._claim_by_id)
            for cid, item in claims.items():
                ref = Ref(kind=RefKind.MEDICAL_CLAIM, id=cid)
                old = new._claim_by_id.pop(cid, None)
                if old is not None:
                    remove(new._claims, (old.subject_ref, old.predicate, old.object_ref), lambda v, cid=cid: v.claim_id != cid)
                    new._info.pop(ref, None)
                    new._entities.discard(ref)
                if item is not None:
                    view, ref, info = cached(item, lambda item=item: _claim_view(item))
                    insert(new._claims, (view.subject_ref, view.predicate, view.object_ref), view, lambda v: v.claim_id)
                    new._claim_by_id[cid] = view
                    new._info[ref] = info
                    new._entities.add(ref)
        if relations:
            new._relations = _defaultdict_copy(self._relations)
            for source, items in relations.items():
                if items:
                    new._relations[source] = [_relation_view(r) for r in items]
                else:
                    new._relations.pop(source, None)
        if redirects:
            new._redirects = dict(self._redirects)
            for retired, survivor in redirects.items():
                if survivor:
                    new._redirects[concept_ref_from_uri(retired)] = concept_ref_from_uri(survivor)
                else:
                    new._redirects.pop(concept_ref_from_uri(retired), None)
        return new

    def index_state(self) -> dict[str, Any]:
        """Everything the reader answers from (non-empty buckets, in order): two snapshots with equal
        `index_state` give the same answer to every query."""

        def buckets(index: dict[Any, list[Any]]) -> dict[Any, list[Any]]:
            return {k: list(v) for k, v in index.items() if v}

        return {
            "revision": self._revision, "mesh_snapshot_id": self._mesh_snapshot_id, "official": id(self._official),
            "concepts": set(self._concepts), "local_by_label": buckets(self._local_by_label),
            "local_by_id": dict(self._local_by_id), "terms": buckets(self._terms),
            "descriptions": buckets(self._descriptions), "claims": buckets(self._claims),
            "info": dict(self._info), "entities": set(self._entities), "relations": buckets(self._relations),
            "redirects": dict(self._redirects),
        }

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
        return ref in self._concepts or ref in self._official.concepts

    def official_term_exists(self, mesh_ref: Ref, surface_norm: str, language: Language) -> bool:
        return (mesh_ref, surface_norm, language) in self._official.terms

    def find_lexical_terms(self, surface_norm: str, language: Language) -> list[LexicalTermView]:
        return list(self._terms.get((surface_norm, language), []))

    def find_descriptions(self, target_ref: Ref, language: Language) -> list[DescriptionView]:
        return list(self._descriptions.get((target_ref, language), []))

    def find_claims(self, subject_ref: Ref, predicate: str, object_ref: Ref) -> list[ClaimView]:
        return list(self._claims.get((subject_ref, predicate, object_ref), []))

    def find_local_concepts_by_label(self, label_norm: str, language: Language) -> list[LocalConceptView]:
        return list(self._local_by_label.get((label_norm, language), []))

    def entity_exists(self, ref: Ref) -> bool:
        return self.concept_exists(ref) or ref in self._entities

    def resolve_concept(self, ref: Ref) -> Ref | None:
        seen: set[Ref] = set()
        current = ref
        while not self.concept_exists(current):
            if current in seen or current not in self._redirects:
                return None
            seen.add(current)
            current = self._redirects[current]
        return current

    def find_concept_relations(self, source_ref: Ref) -> list[ConceptRelationView]:
        return list(self._relations.get(source_ref, []))

    def get_local_concept(self, ref: Ref) -> LocalConceptView | None:
        if ref.kind is not RefKind.LOCAL_CONCEPT:
            return None
        resolved = self.resolve_concept(ref)
        return self._local_by_id.get(resolved.id) if resolved is not None else None

    def information_object(self, ref: Ref) -> InformationObjectView | None:
        return self._info.get(ref)

    def redirects(self) -> dict[Ref, Ref]:
        return dict(self._redirects)

    # ---------------------------------------------- AlignmentKGReader (Module 3)

    def all_lexical_terms(self) -> list[LexicalTermView]:
        return [t for terms in self._terms.values() for t in terms]

    def all_local_concepts(self) -> list[LocalConceptView]:
        return [c for concepts in self._local_by_label.values() for c in concepts]


class InMemoryProposalLedger:
    """Mirrors the `update_proposals` table: UNIQUE(idempotency_key) (§10.6)."""

    def __init__(self) -> None:
        self._by_idem: dict[str, UpdateProposal] = {}
        self._key_by_id: dict[str, str] = {}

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

    def find_dependents(self, proposal_id: str) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if proposal_id in p.depends_on]

    def find_open_by_action(self, action: UpdateAction) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values()
                if p.action is action and p.mutates_kg and p.status in DEDUP_BLOCKING_STATUSES]

    def upsert(self, proposal: UpdateProposal) -> tuple[UpdateProposal, bool]:
        existing = self._by_idem.get(proposal.idempotency_key)
        if existing is not None:
            return existing, False
        self._by_idem[proposal.idempotency_key] = proposal
        self._key_by_id[proposal.proposal_id] = proposal.idempotency_key
        return proposal, True

    # ------------------------------------------------ ProposalStore (Module 5)

    def get(self, proposal_id: str) -> UpdateProposal | None:
        key = self._key_by_id.get(proposal_id)
        return self._by_idem.get(key) if key else None

    def compare_and_set_status(
        self, proposal_id: str, expected: ProposalStatus, new: ProposalStatus
    ) -> UpdateProposal:
        current = self.get(proposal_id)
        if current is None:
            raise KeyError(proposal_id)
        if current.status is not expected:
            raise ConcurrentStatusChange(f"{proposal_id}: expected {expected}, found {current.status}")
        updated = current.model_copy(update={"status": new})
        self._by_idem[current.idempotency_key] = updated
        return updated

    def find_by_status(self, status: ProposalStatus) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if p.status is status]

    def find_by_dedup_key(self, dedup_key: str) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if p.dedup_key == dedup_key]

    def find_by_document_version(self, document_version_id: str) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if p.document_version_id == document_version_id]

    def find_duplicates_of(self, proposal_id: str) -> list[UpdateProposal]:
        return [p for p in self._by_idem.values() if p.payload.get("duplicate_of_proposal_id") == proposal_id]

    def set_status(self, proposal_id: str, status) -> UpdateProposal:
        """Test helper standing in for Module 6 status transitions (no state-machine check)."""
        current = self.get(proposal_id)
        if current is None:
            raise KeyError(proposal_id)
        return self.compare_and_set_status(proposal_id, current.status, ProposalStatus(status))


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


# ------------------------------------------------------------------ Module 5


class InMemoryUpstreamStore:
    """What modules 1–3 persisted: extractions, alignments, document texts, versions, sources.

    Fixture format (JSON):

    {
      "sources": [{"source_id": "s1", "trust_tier": "UNASSESSED", "approved": true, "enabled": true,
                   "allow_store": true, "license_policy": "...", "source_cluster_id": null}],
      "document_versions": [{"document_version_id": "dv_1", "document_id": "d1", "source_id": "s1",
                             "language": "vi", "status": "CURRENT"}],
      "document_texts": [{"document_version_id": "dv_1", "text": "<normalized document text>"}],
      "extractions": [<ExtractionResult 2.0>], "alignments": [<AlignmentResult>]
    }
    """

    def __init__(self) -> None:
        self._extractions: dict[str, ExtractionResult] = {}
        self._alignments: dict[str, AlignmentResult] = {}
        self._texts: dict[str, DocumentTextView] = {}
        self._versions: dict[str, DocumentVersionView] = {}
        self._sources: dict[str, SourceView] = {}

    @classmethod
    def from_json_file(cls, path: str | Path) -> InMemoryUpstreamStore:
        store = cls()
        store.load(json.loads(Path(path).read_text(encoding="utf-8")))
        return store

    def load(self, data: dict[str, Any]) -> None:
        for src in data.get("sources", []):
            self.add_source(SourceView(**src))
        for dv in data.get("document_versions", []):
            self.add_document_version(DocumentVersionView(**dv))
        for doc in data.get("document_texts", []):
            self.add_document_text(doc["document_version_id"], doc["text"])
        for extraction in data.get("extractions", []):
            self.add_extraction(ExtractionResult.model_validate(extraction))
        for alignment in data.get("alignments", []):
            self.add_alignment(AlignmentResult.model_validate(alignment))

    def add_extraction(self, extraction: ExtractionResult) -> None:
        self._extractions[extraction.extraction_run_id] = extraction

    def add_alignment(self, alignment: AlignmentResult) -> None:
        self._alignments[alignment.alignment_run_id] = alignment

    def add_document_text(self, document_version_id: str, text: str, text_hash: str | None = None) -> None:
        self._texts[document_version_id] = DocumentTextView(document_version_id, text, text_hash or sha256_hex(text))

    def add_document_version(self, view: DocumentVersionView) -> None:
        self._versions[view.document_version_id] = view

    def add_source(self, view: SourceView) -> None:
        self._sources[view.source_id] = view

    def set_version_status(
        self, document_version_id: str, status: VersionStatus, superseded_by: str | None = None
    ) -> None:
        """Stands in for Module 1 updating the document registry (§13.1)."""
        old = self._versions[document_version_id]
        self._versions[document_version_id] = DocumentVersionView(
            old.document_version_id, old.document_id, old.source_id, old.language, status, superseded_by
        )

    def get_extraction(self, extraction_run_id: str) -> ExtractionResult | None:
        return self._extractions.get(extraction_run_id)

    def get_alignment(self, alignment_run_id: str) -> AlignmentResult | None:
        return self._alignments.get(alignment_run_id)

    def get_document_text(self, document_version_id: str) -> DocumentTextView | None:
        return self._texts.get(document_version_id)

    def get_document_version(self, document_version_id: str) -> DocumentVersionView | None:
        return self._versions.get(document_version_id)

    def get_source(self, source_id: str) -> SourceView | None:
        return self._sources.get(source_id)


class InMemoryValidationRepository:
    """Mirrors `validation_runs`: UNIQUE(validation_run_id); runs are never overwritten."""

    def __init__(self) -> None:
        self._runs: dict[str, ValidationResult] = {}
        self._by_key: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._runs)

    def all(self) -> list[ValidationResult]:
        return list(self._runs.values())

    def get(self, validation_run_id: str) -> ValidationResult | None:
        return self._runs.get(validation_run_id)

    def get_by_key(self, validation_key: str) -> ValidationResult | None:
        run_id = self._by_key.get(validation_key)
        return self._runs.get(run_id) if run_id else None

    def save(self, result: ValidationResult) -> tuple[ValidationResult, bool]:
        existing = self._runs.get(result.validation_run_id)
        if existing is not None:
            return existing, False
        self._runs[result.validation_run_id] = result
        self._by_key[result.validation_key] = result.validation_run_id
        return result, True

    def for_proposal(self, proposal_id: str) -> list[ValidationResult]:
        return [r for r in self._runs.values() if r.proposal_id == proposal_id]

    def latest_for(self, proposal_id: str) -> ValidationResult | None:
        runs = self.for_proposal(proposal_id)
        return runs[-1] if runs else None


class InMemoryReviewRepository:
    def __init__(self) -> None:
        self._tasks: dict[str, ReviewTask] = {}

    def __len__(self) -> int:
        return len(self._tasks)

    def all(self) -> list[ReviewTask]:
        return list(self._tasks.values())

    def get(self, review_task_id: str) -> ReviewTask | None:
        return self._tasks.get(review_task_id)

    def add(self, task: ReviewTask) -> tuple[ReviewTask, bool]:
        existing = self._tasks.get(task.review_task_id)
        if existing is not None:
            return existing, False
        self._tasks[task.review_task_id] = task
        return task, True

    def replace(self, task: ReviewTask) -> None:
        if task.review_task_id not in self._tasks:
            raise KeyError(task.review_task_id)
        self._tasks[task.review_task_id] = task

    def for_proposal(self, proposal_id: str) -> list[ReviewTask]:
        return [t for t in self._tasks.values() if t.proposal_id == proposal_id]

    def open_tasks(self) -> list[ReviewTask]:
        return [t for t in self._tasks.values() if t.status is ReviewTaskStatus.OPEN]


class InMemoryAuditLog:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []
        self._ids: set[str] = set()

    def append(self, entry: AuditEntry) -> bool:
        if entry.audit_id in self._ids:
            return False
        self._ids.add(entry.audit_id)
        self.entries.append(entry)
        return True

    def for_proposal(self, proposal_id: str) -> list[AuditEntry]:
        return [e for e in self.entries if e.proposal_id == proposal_id]


class InMemoryProcessedEvents:
    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()

    def is_processed(self, consumer: str, event_id: str) -> bool:
        return (consumer, event_id) in self._seen

    def mark_processed(self, consumer: str, event_id: str) -> bool:
        key = (consumer, event_id)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


class InMemoryAlignmentRepository:
    """Mirrors `alignment_runs` (§10.5): UNIQUE(alignment_key); records are immutable."""

    def __init__(self) -> None:
        self._by_key: dict[str, AlignmentRunRecord] = {}
        self._key_by_id: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._by_key)

    def all(self) -> list[AlignmentRunRecord]:
        return list(self._by_key.values())

    def get(self, alignment_run_id: str) -> AlignmentRunRecord | None:
        key = self._key_by_id.get(alignment_run_id)
        return self._by_key.get(key) if key else None

    def get_by_key(self, alignment_key: str) -> AlignmentRunRecord | None:
        return self._by_key.get(alignment_key)

    def save(self, record: AlignmentRunRecord) -> tuple[AlignmentRunRecord, bool]:
        existing = self._by_key.get(record.alignment_key)
        if existing is not None:
            return existing, False
        self._by_key[record.alignment_key] = record
        self._key_by_id[record.result.alignment_run_id] = record.alignment_key
        return record, True

    def for_extraction(self, extraction_run_id: str) -> list[AlignmentRunRecord]:
        return [r for r in self._by_key.values() if r.request.extraction_run_id == extraction_run_id]


# ------------------------------------------------------------------ Module 6


class InMemoryUpdateEventRepository:
    """Mirrors `update_events` (§10.6): append-only, UNIQUE(update_event_id), one APPLY per proposal."""

    def __init__(self) -> None:
        self._events: dict[str, UpdateEvent] = {}
        self._apply_by_proposal: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._events)

    def all(self) -> list[UpdateEvent]:
        return sorted(self._events.values(), key=lambda e: e.graph_revision_after)

    def get(self, update_event_id: str) -> UpdateEvent | None:
        return self._events.get(update_event_id)

    def save(self, event: UpdateEvent) -> tuple[UpdateEvent, bool]:
        existing = self._events.get(event.update_event_id)
        if existing is None and event.kind is UpdateKind.APPLY and event.proposal_id is not None:
            existing = self.apply_event_for(event.proposal_id)
        if existing is not None:
            return existing, False
        self._events[event.update_event_id] = event
        if event.kind is UpdateKind.APPLY and event.proposal_id is not None:
            self._apply_by_proposal[event.proposal_id] = event.update_event_id
        return event, True

    def apply_event_for(self, proposal_id: str) -> UpdateEvent | None:
        event_id = self._apply_by_proposal.get(proposal_id)
        return self._events.get(event_id) if event_id else None

    def for_proposal(self, proposal_id: str) -> list[UpdateEvent]:
        return [e for e in self.all() if e.proposal_id == proposal_id]

    def of_kind(self, kind: UpdateKind) -> list[UpdateEvent]:
        return [e for e in self.all() if e.kind is kind]
