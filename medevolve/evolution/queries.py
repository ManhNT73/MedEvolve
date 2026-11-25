"""Read side of Module 6 (§12.2 `GET /v1/concepts/{id}`, `/v1/claims/{id}/evidence`,
`/v1/kg/revisions/{id}`, `/v1/update-events`). Plain functions over the graph and the event log,
ready to be wrapped by an HTTP layer. Every answer can be asked at a past revision (E2E-05).

`concept_view` / `export_local_layer` follow local-layer-design.md: a concept (official MeSH record or
local concept in its MeSH-compatible record structure) is returned together with its *local
information* — aliases[], descriptions[], claims[] (information objects, each with its own language,
evidence and review status) — and its allowed links (typed relations, unconfirmed candidate matches,
merge redirects)."""

from __future__ import annotations

from typing import Any

from medevolve.domain.enums import RefKind
from medevolve.domain.evolution import VISIBLE_STATUSES, EdgeType, NodeKey, NodeLabel, UpdateEvent, UpdateKind
from medevolve.domain.local_layer import (
    PREFERRED_LABEL_TERM,
    AliasObject,
    ClaimObject,
    ConceptLink,
    ConceptView,
    DescriptionObject,
    EvidenceRef,
    LocalConceptRecord,
    LocalInformation,
    LocalTerm,
)
from medevolve.domain.ports import UpdateEventRepository
from medevolve.domain.refs import Ref, concept_ref_from_uri
from medevolve.persistence.graph_memory import GraphState, InMemoryGraphStore, node_key_for, ref_for

_EVIDENCE_EDGES = (EdgeType.SUPPORTED_BY, EdgeType.REFUTED_BY, EdgeType.HAS_CONTEXT)


class GraphQueries:
    def __init__(self, graph: InMemoryGraphStore, events: UpdateEventRepository):
        self.graph = graph
        self.events = events

    def _state(self, revision: int | None) -> GraphState:
        return self.graph.state if revision is None else self.graph.state_at(revision)

    def concept(self, concept_id: str, *, revision: int | None = None) -> dict[str, Any] | None:
        """An official or local concept with what the local layer says about it (all statuses shown)."""
        ref = concept_ref_from_uri(concept_id)
        state = self._state(revision)
        key = node_key_for(ref)
        props = state.node(key)
        if props is None:
            return None
        official_terms = []
        for ekey, _ in state.iter_edges(types=[EdgeType.HAS_TERM], source=key):
            t = state.node(ekey.target) or {}
            official_terms.append({"label": t.get("label"), "lang": t.get("lang"), "record_status": t.get("record_status")})

        def incoming(etype: EdgeType) -> list[dict[str, Any]]:
            return [
                {"id": e.source.id, "edge": dict(eprops), "node": dict(state.node(e.source) or {})}
                for e, eprops in state.iter_edges(types=[etype], target=key)
            ]

        return {
            "ref": ref.model_dump(mode="json"),
            "official": ref.kind is RefKind.MESH_RECORD,
            "revision": state.revision,
            "mesh_snapshot_id": state.mesh_snapshot_id,
            "properties": dict(props),
            "official_terms": sorted(official_terms, key=lambda t: (t["lang"] or "", t["label"] or "")),
            "local_terms": incoming(EdgeType.DENOTES),
            "descriptions": incoming(EdgeType.DESCRIBES),
            "claims_as_subject": incoming(EdgeType.ABOUT_SUBJECT),
            "claims_as_object": incoming(EdgeType.ABOUT_OBJECT),
            "candidate_matches": [
                {"target": e.target.id, "edge": dict(eprops)}
                for e, eprops in state.iter_edges(types=[EdgeType.CANDIDATE_MATCH], source=key)
            ],
        }

    # -------------------------------------------------------------- local layer view

    def concept_view(
        self, concept_id: str, *, revision: int | None = None, include_retired: bool = False
    ) -> ConceptView | None:
        """A concept with its local information and allowed links (local-layer-design.md §1–2).

        By default only visible records (ACTIVE / NEEDS_REVALIDATION) are returned; `include_retired`
        adds rolled-back, retracted and merged ones (history is never deleted)."""
        ref = concept_ref_from_uri(concept_id)
        state = self._state(revision)
        key = node_key_for(ref)
        props = state.node(key)
        if props is None:
            return None
        shown = (lambda p: True) if include_retired else (lambda p: p.get("record_status", "ACTIVE") in VISIBLE_STATUSES)
        info = self._local_information(state, key, shown)
        if ref.kind is RefKind.MESH_RECORD:
            terms = []
            for ekey, _ in state.iter_edges(types=[EdgeType.HAS_TERM], source=key):
                t = state.node(ekey.target) or {}
                terms.append({"label": t.get("label"), "lang": t.get("lang"), "record_status": t.get("record_status")})
            concept: dict[str, Any] = {
                "mesh_id": ref.id.removeprefix("mesh:"),
                "record_status": props.get("record_status"),
                "terms": sorted(terms, key=lambda t: (t["lang"] or "", t["label"] or "")),
            }
            layer = "MESH"
        else:
            concept = self._local_record(state, key, props, info).model_dump(mode="json")
            layer = "LOCAL"
        return ConceptView(
            ref=ref, layer=layer, revision=state.revision, mesh_snapshot_id=state.mesh_snapshot_id,
            concept=concept, local_information=info, links=self._links(state, key, shown),
        )

    def export_local_layer(self, *, revision: int | None = None) -> list[ConceptView]:
        """Every concept the local layer says something about: all visible local concepts, and the MeSH
        records that carry local information or links."""
        state = self._state(revision)
        ids: set[str] = set()
        for key, props in state.iter_nodes(NodeLabel.LOCAL_CONCEPT):
            if props.get("record_status", "ACTIVE") in VISIBLE_STATUSES:
                ids.add(key.id)
        for etype in (EdgeType.DENOTES, EdgeType.DESCRIBES, EdgeType.ABOUT_SUBJECT, EdgeType.ABOUT_OBJECT,
                      EdgeType.CONCEPT_RELATION, EdgeType.CANDIDATE_MATCH):
            for ekey, eprops in state.iter_edges(types=[etype]):
                if eprops.get("record_status", "ACTIVE") in VISIBLE_STATUSES and ekey.target.label is NodeLabel.MESH_RECORD:
                    ids.add(ekey.target.id)
        views = [self.concept_view(cid, revision=revision) for cid in sorted(ids)]
        return [v for v in views if v is not None]

    @staticmethod
    def _evidence(state: GraphState, key: NodeKey) -> list[EvidenceRef]:
        out = []
        for ekey, eprops in state.iter_edges(types=_EVIDENCE_EDGES, source=key):
            if eprops.get("record_status", "ACTIVE") in VISIBLE_STATUSES:
                out.append(EvidenceRef(evidence_id=ekey.target.id, stance=eprops.get("stance")))
        return sorted(out, key=lambda e: e.evidence_id)

    def _local_information(self, state: GraphState, key: NodeKey, shown: Any) -> LocalInformation:
        aliases, descriptions, claims = [], [], []
        target_ref = ref_for(key)
        for ekey, eprops in state.iter_edges(types=[EdgeType.DENOTES], target=key):
            term = state.node(ekey.source) or {}
            if not shown(eprops) or eprops.get("basis") == "PROVISIONAL_LABEL_IDENTITY":
                continue  # the label of a local concept is a term of its record, not an alias object
            aliases.append(AliasObject(
                object_id=ekey.source.id, target_ref=target_ref, surface=term.get("surface", ""),
                language=eprops.get("language") or term.get("language", ""), term_type=term.get("term_type", "SYNONYM"),
                mapping_type=eprops.get("mapping_type"), review_status=eprops.get("mapping_status"),
                record_status=eprops.get("record_status", "ACTIVE"), proposal_id=eprops.get("proposal_id"),
                evidence=[EvidenceRef(evidence_id=e) for e in sorted(eprops.get("evidence_ids", []))]
                or self._evidence(state, ekey.source),
            ))
        for ekey, eprops in state.iter_edges(types=[EdgeType.DESCRIBES], target=key):
            d = state.node(ekey.source) or {}
            if not (shown(eprops) and shown(d)):
                continue
            descriptions.append(DescriptionObject(
                object_id=ekey.source.id, target_ref=target_ref, text=d.get("text", ""), language=d.get("language", ""),
                description_type=d.get("description_type", "GENERAL"), review_status=d.get("validation_status"),
                record_status=d.get("record_status", "ACTIVE"), proposal_id=d.get("proposal_id"),
                evidence=self._evidence(state, ekey.source),
            ))
        for role, etype in (("SUBJECT", EdgeType.ABOUT_SUBJECT), ("OBJECT", EdgeType.ABOUT_OBJECT)):
            for ekey, eprops in state.iter_edges(types=[etype], target=key):
                c = state.node(ekey.source) or {}
                if not (shown(eprops) and shown(c)):
                    continue
                claims.append(ClaimObject(
                    object_id=ekey.source.id, role=role, subject_ref=Ref.model_validate(c["subject_ref"]),
                    predicate=c.get("predicate", ""), object_ref=Ref.model_validate(c["object_ref"]),
                    polarity=c.get("polarity", "POSITIVE"), modality=c.get("modality", "ASSERTED"),
                    qualifiers=c.get("qualifiers", []), language=c.get("language"),
                    review_status=c.get("validation_status"), record_status=c.get("record_status", "ACTIVE"),
                    proposal_id=c.get("proposal_id"), evidence=self._evidence(state, ekey.source),
                ))
        return LocalInformation(
            aliases=sorted(aliases, key=lambda a: (a.language, a.surface, a.object_id)),
            descriptions=sorted(descriptions, key=lambda d: d.object_id),
            claims=sorted(claims, key=lambda c: (c.role, c.object_id)),
        )

    @staticmethod
    def _local_record(state: GraphState, key: NodeKey, props: dict[str, Any], info: LocalInformation) -> LocalConceptRecord:
        """The MeSH-compatible record of a local concept: the stored structure (or, for seeded concepts,
        one built from the preferred label), plus accepted same-language aliases as further terms of the
        preferred concept and an accepted DEFINITION description as its scope note."""
        language = props["language"]
        concepts = [dict(c) for c in props.get("concepts") or [{
            "preferred": True, "relation_to_preferred": None, "scope_note": None,
            "terms": [{"label": props.get("preferred_label") or key.id, "lang": language,
                       "term_type": PREFERRED_LABEL_TERM, "concept_preferred": True, "record_preferred": True}],
        }]]
        preferred = next(c for c in concepts if c.get("preferred"))
        terms = [LocalTerm.model_validate({**t, "status": props.get("status")}) for t in preferred["terms"]]
        seen = {(t.label, t.lang) for t in terms}
        for alias in info.aliases:
            if alias.language == language and alias.mapping_type in ("EXACT", "SYNONYM") and (alias.surface, alias.language) not in seen:
                terms.append(LocalTerm(label=alias.surface, lang=alias.language, term_type=alias.term_type,
                                       term_id=alias.object_id, status=alias.review_status))
                seen.add((alias.surface, alias.language))
        preferred["terms"] = [t.model_dump(mode="json") for t in terms]
        if not preferred.get("scope_note"):
            definition = next((d for d in info.descriptions
                               if d.description_type == "DEFINITION" and d.language == language), None)
            preferred["scope_note"] = definition.text if definition else None
        return LocalConceptRecord(
            concept_id=key.id, preferred_label=props.get("preferred_label") or key.id, language=language,
            entity_type=props.get("entity_type"), status=props.get("status", "PROVISIONAL"),
            record_status=props.get("record_status", "ACTIVE"), concepts=concepts,
            evidence_ids=sorted(props.get("evidence_ids", [])), proposal_id=props.get("proposal_id"),
        )

    @staticmethod
    def _links(state: GraphState, key: NodeKey, shown: Any) -> list[ConceptLink]:
        out = []
        for etype in (EdgeType.CONCEPT_RELATION, EdgeType.CANDIDATE_MATCH, EdgeType.SUPERSEDED_BY):
            for direction, ends in (("OUT", {"source": key}), ("IN", {"target": key})):
                for ekey, eprops in state.iter_edges(types=[etype], **ends):
                    if not shown(eprops):
                        continue
                    other = ref_for(ekey.target if direction == "OUT" else ekey.source)
                    if other is None:
                        continue
                    out.append(ConceptLink(
                        link_type=etype.value, direction=direction, other_ref=other,
                        relation=eprops.get("relation") or eprops.get("semantic_relation"),
                        status=eprops.get("status") or eprops.get("mapping_status"),
                        record_status=eprops.get("record_status", "ACTIVE"),
                        evidence_ids=sorted(eprops.get("evidence_ids", [])),
                    ))
        return sorted(out, key=lambda link: (link.link_type, link.direction, link.other_ref.id))

    def evidence_of(self, ref: Ref, *, revision: int | None = None) -> list[dict[str, Any]]:
        """Entity -> Evidence -> DocumentVersion -> Source (§10.3 provenance chain)."""
        state = self._state(revision)
        out = []
        for ekey, eprops in state.iter_edges(types=_EVIDENCE_EDGES, source=node_key_for(ref)):
            evidence = state.node(ekey.target) or {}
            dv_key = NodeKey(label=NodeLabel.DOCUMENT_VERSION, id=evidence.get("document_version_id", ""))
            version = state.node(dv_key) or {}
            source = state.node(NodeKey(label=NodeLabel.SOURCE, id=version.get("source_id", ""))) or {}
            out.append({
                "relation": ekey.type.value,
                "link_status": eprops.get("record_status"),
                "proposal_id": eprops.get("proposal_id"),
                "evidence": dict(evidence),
                "document_version": dict(version),
                "source": dict(source),
            })
        return sorted(out, key=lambda r: r["evidence"].get("evidence_id", ""))

    def claim_evidence(self, claim_id: str, *, revision: int | None = None) -> list[dict[str, Any]]:
        return self.evidence_of(Ref(kind=RefKind.MEDICAL_CLAIM, id=claim_id), revision=revision)

    def revision(self, revision: int) -> dict[str, Any] | None:
        """`kg_revisions` row: which update produced this revision."""
        commit = next((c for c in self.graph.commits() if c.revision_after == revision), None)
        if commit is None:
            return None
        return {
            "revision_id": commit.revision_after,
            "parent_revision": commit.revision_before,
            "update_event_id": commit.update_event_id,
            "kind": commit.kind.value,
            "proposal_id": commit.proposal_id,
            "mesh_snapshot_id": commit.mesh_snapshot_id,
            "applied_at": commit.committed_at,
            "op_count": len(commit.ops),
        }

    def update_events(self, *, proposal_id: str | None = None, kind: UpdateKind | None = None) -> list[UpdateEvent]:
        events = self.events.for_proposal(proposal_id) if proposal_id else self.events.all()
        return [e for e in events if kind is None or e.kind is kind]
