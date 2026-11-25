"""Validated proposal -> graph patch (§9.5), plus the guards of §9.2 / §21.3. Pure: reads, never writes.

Every local node/edge the patch creates carries `origin=MEDEVOLVE`, the proposal and update event
IDs and its evidence; evidence is linked to its document version and source (§10.3). New record IDs
derive from the proposal (or, for local concepts, are the deterministic `MEDE:LC:<uuid5>` Module 4
put in the payload), so a retried apply MERGEs onto the same records.

Local layer (local-layer-design.md): the patch writes either *information objects* — an alias (a
LexicalTerm and its DENOTES edge), a description or a claim, each tagged `info_kind`, with its language
and the concept reference it attaches to (`target_ref`, or `subject_ref`/`object_ref`) — or the *local
concept graph*: a new concept stored in the MeSH-compatible record structure (Record -> Concepts[] ->
Terms[]), relations and merges. The language scope is re-checked on the patch (VI–EN, VI–VI, ZH–EN,
ZH–ZH only): a violation is `PatchInvalid`.

Two kinds of failure:
* `PatchConflict` — the graph no longer satisfies the proposal's preconditions (target gone,
  duplicate appeared). The change may still be right on the new graph: 409 + revalidation.
* `PatchInvalid` — the proposal breaks an invariant whatever the graph (official MeSH field,
  non-exact DENOTES, provenance missing): 422, never applied.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.enums import (
    RESOLVABLE_MAPPING_TYPES,
    Language,
    MappingType,
    RefKind,
    Stance,
    UpdateAction,
)
from medevolve.domain.errors import OfficialMeshMutationError
from medevolve.domain.evolution import (
    OFFICIAL_EDGES,
    OFFICIAL_LABELS,
    PROVENANCE_LABELS,
    VISIBLE_STATUSES,
    EdgeKey,
    EdgeType,
    NodeKey,
    NodeLabel,
    PatchOp,
    RecordStatus,
)
from medevolve.domain.hashing import evolution_id_for, local_concept_id_from_key
from medevolve.domain.local_layer import (
    InformationKind,
    concept_pair_allowed,
    initial_local_record_props,
    local_pair_allowed,
    scope_language,
)
from medevolve.domain.normalization import description_content_hash, normalize_surface, qualifiers_hash
from medevolve.domain.policies import assert_no_official_mesh_mutation
from medevolve.domain.ports import DocumentVersionView, SourceView, UpstreamRecords
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref, concept_ref_from_uri
from medevolve.enrichment.deduplicator import provisional_dedup_key
from medevolve.persistence.graph_memory import (
    GraphState,
    claim_key,
    concept_key,
    description_key,
    entity_key,
    lexical_key,
    local_label_key,
    node_key_for,
    ref_for,
    relation_key,
)

ORIGIN = "MEDEVOLVE"
ACTIVE = RecordStatus.ACTIVE.value
_STANCE_EDGE = {
    Stance.SUPPORTS.value: EdgeType.SUPPORTED_BY,
    Stance.REFUTES.value: EdgeType.REFUTED_BY,
    Stance.CONTEXT_ONLY.value: EdgeType.HAS_CONTEXT,
    Stance.INSUFFICIENT.value: EdgeType.HAS_CONTEXT,
}
# Edges that reference a concept and move to the survivor on MERGE_LOCAL (§9.5).
_REFERENCING_EDGES = (EdgeType.DENOTES, EdgeType.DESCRIBES, EdgeType.ABOUT_SUBJECT, EdgeType.ABOUT_OBJECT)


class PatchConflict(Exception):
    def __init__(self, codes: list[str], **detail: Any):
        super().__init__(", ".join(codes))
        self.codes = codes
        self.detail = detail


class PatchInvalid(Exception):
    def __init__(self, codes: list[str], **detail: Any):
        super().__init__(", ".join(codes))
        self.codes = codes
        self.detail = detail


# ------------------------------------------------------------------ IDs


def local_term_id(surface_norm: str, language: str) -> str:
    """One LexicalTerm per (normalized surface, language); polysemy = several DENOTES edges."""
    return "MEDE:LT:" + evolution_id_for("lexical-term", surface_norm, language)


def description_id_for(proposal_id: str) -> str:
    return "MEDE:DESC:" + evolution_id_for("description", proposal_id)


def claim_id_for(proposal_id: str) -> str:
    return "MEDE:CLAIM:" + evolution_id_for("claim", proposal_id)


# ------------------------------------------------------------------ provenance


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    document_version_id: str
    start_char: int
    end_char: int
    quote_hash: str
    version: DocumentVersionView
    source: SourceView


def resolve_evidence(proposal: UpdateProposal, upstream: UpstreamRecords, evidence_ids: Iterable[str]) -> list[EvidenceRecord]:
    """Each local record must trace back to evidence, document version and source (§21.3)."""
    wanted = list(dict.fromkeys(evidence_ids))
    extraction = upstream.get_extraction(proposal.extraction_run_id)
    if extraction is None:
        raise PatchInvalid(["PROVENANCE_EXTRACTION_MISSING"], extraction_run_id=proposal.extraction_run_id)
    spans = {s.evidence_id: s for s in extraction.evidence_spans}
    out = []
    for eid in wanted:
        span = spans.get(eid)
        if span is None:
            raise PatchInvalid(["PROVENANCE_EVIDENCE_MISSING"], evidence_id=eid)
        version = upstream.get_document_version(span.document_version_id)
        if version is None:
            raise PatchInvalid(["PROVENANCE_DOCUMENT_VERSION_MISSING"], document_version_id=span.document_version_id)
        source = upstream.get_source(version.source_id)
        if source is None:
            raise PatchInvalid(["PROVENANCE_SOURCE_MISSING"], source_id=version.source_id)
        out.append(EvidenceRecord(eid, span.document_version_id, span.start_char, span.end_char, span.quote_hash,
                                  version, source))
    return out


# ------------------------------------------------------------------ result


@dataclass
class BuiltPatch:
    ops: list[PatchOp]
    target_ref_after: Ref | None
    # Lookup keys the validation of this proposal read: an intermediate commit that wrote any of
    # them invalidates the approval (§13.3).
    read_keys: set[str]
    evidence: list[EvidenceRecord]
    merged_duplicate_proposal_ids: list[str] = field(default_factory=list)
    # Retired concept ref key -> surviving concept id the patch used instead (MERGE redirects).
    redirected_refs: dict[str, str] = field(default_factory=dict)

    @property
    def evidence_ids(self) -> list[str]:
        return sorted({e.evidence_id for e in self.evidence})

    @property
    def document_version_ids(self) -> list[str]:
        return sorted({e.document_version_id for e in self.evidence})

    @property
    def source_ids(self) -> list[str]:
        return sorted({e.source.source_id for e in self.evidence})


def read_keys_for(proposal: UpdateProposal) -> set[str]:
    """What V3/V6 looked up in the KG for this proposal (validation gates, §8.2)."""
    pl, a = proposal.payload, proposal.action
    keys: set[str] = set()
    if proposal.target_ref is not None and proposal.target_ref.kind in (RefKind.MESH_RECORD, RefKind.LOCAL_CONCEPT):
        keys.add(concept_key(proposal.target_ref))
    if a in (UpdateAction.ENRICH_LEXICAL, UpdateAction.LINK):
        keys.add(lexical_key(pl["surface_norm"], pl["language"]))
        if a is UpdateAction.LINK:
            keys.add(entity_key(Ref(kind=RefKind.LEXICAL_TERM, id=pl["term_id"])))
    elif a is UpdateAction.ENRICH_DESCRIPTION and proposal.target_ref is not None:
        keys.add(description_key(proposal.target_ref, pl["language"]))
    elif a is UpdateAction.ENRICH_CLAIM:
        s, o = Ref.model_validate(pl["subject_ref"]), Ref.model_validate(pl["object_ref"])
        keys |= {concept_key(s), concept_key(o), claim_key(s, pl["predicate"], o)}
    elif a is UpdateAction.CREATE_PROVISIONAL:
        lc = Ref(kind=RefKind.LOCAL_CONCEPT, id=pl["proposed_local_concept_id"])
        keys |= {concept_key(lc), entity_key(lc), local_label_key(pl["label_norm"], pl["language"]),
                 lexical_key(pl["label_norm"], pl["language"])}
    elif a is UpdateAction.LINK_RELATION:
        source = Ref.model_validate(pl["source_ref"])
        keys |= {concept_key(source), relation_key(source)}
    elif a is UpdateAction.MERGE_LOCAL:
        for f in ("survivor_ref", "merged_ref"):
            keys.add(concept_key(Ref.model_validate(pl[f])))
    elif a is UpdateAction.ATTACH_EVIDENCE:
        entity = Ref.model_validate(pl["entity_ref"])
        keys.add(entity_key(entity))
        if entity.kind is RefKind.LOCAL_CONCEPT:
            keys.add(concept_key(entity))
    return keys


# ------------------------------------------------------------------ guards


def assert_patch_local_only(ops: Sequence[PatchOp]) -> None:
    """§9.2 rules 1, 2 and 4 checked on the patch itself (defence in depth after the proposal guard)."""
    for op in ops:
        if op.node is not None and op.node.label in OFFICIAL_LABELS:
            raise PatchInvalid(["OFFICIAL_MESH_RECORD_IN_PATCH"], node=op.node.id)
        if op.edge is not None:
            if op.edge.type in OFFICIAL_EDGES or op.edge.source.label in OFFICIAL_LABELS:
                raise PatchInvalid(["OFFICIAL_MESH_EDGE_IN_PATCH"], edge=str(op.edge.key()))
        creates_local = (op.op == "CREATE_NODE" and op.node is not None and op.node.label not in PROVENANCE_LABELS) or (
            op.op == "UPSERT_EDGE" and op.edge is not None and op.edge.source.label not in PROVENANCE_LABELS
        )
        if creates_local:
            if op.props.get("origin") != ORIGIN or not op.props.get("proposal_id"):
                raise PatchInvalid(["LOCAL_RECORD_WITHOUT_ORIGIN"], op=op.op)
        if op.op == "CREATE_NODE" and op.node is not None and op.node.label not in PROVENANCE_LABELS:
            if not op.props.get("evidence_ids"):
                raise PatchInvalid(["LOCAL_RECORD_WITHOUT_EVIDENCE"], node=op.node.id)
        if op.edge is not None and op.edge.type is EdgeType.DENOTES and op.op == "UPSERT_EDGE":
            if op.props.get("mapping_type") not in {t.value for t in RESOLVABLE_MAPPING_TYPES}:
                # §9.2 rule 4: a candidate match never becomes a DENOTES (exact) link.
                raise PatchInvalid(["CANDIDATE_MATCH_UPGRADED_TO_EXACT"], mapping_type=op.props.get("mapping_type"))


# ------------------------------------------------------------------ builder


class PatchBuilder:
    def __init__(self, state: GraphState, upstream: UpstreamRecords):
        self.state = state
        self.upstream = upstream

    # -------------------------------------------------------------- entry

    def build(
        self,
        proposal: UpdateProposal,
        *,
        update_event_id: str,
        validation_run_id: str,
        duplicates: Sequence[UpdateProposal] = (),
    ) -> BuiltPatch:
        if not proposal.mutates_kg:
            raise PatchInvalid(["NON_MUTATING_ACTION"], action=proposal.action.value)
        try:
            # §16.5: re-run the guard on the stored row; the ledger may have been tampered with.
            assert_no_official_mesh_mutation(proposal.action, proposal.target_ref, proposal.payload)
            proposal.typed_payload()
        except OfficialMeshMutationError as exc:
            raise PatchInvalid(["OFFICIAL_MESH_MUTATION"], error=str(exc)) from exc
        except ValueError as exc:
            raise PatchInvalid(["PAYLOAD_CONTRACT_VIOLATION"], error=str(exc)) from exc

        evidence = resolve_evidence(proposal, self.upstream, proposal.evidence_ids)
        extraction = self.upstream.get_extraction(proposal.extraction_run_id)
        # Language of the source the proposal comes from (information objects are bound to it).
        self._source_language = str(extraction.language) if extraction is not None else None
        extra: list[EvidenceRecord] = []
        merged_ids: list[str] = []
        for dup in duplicates:
            new_ids = [e for e in dup.payload.get("additional_evidence_ids", []) if e not in proposal.evidence_ids]
            if new_ids:
                extra.extend(resolve_evidence(dup, self.upstream, new_ids))
                merged_ids.append(dup.proposal_id)

        self._prov = {
            "origin": ORIGIN,
            "proposal_id": proposal.proposal_id,
            "update_event_id": update_event_id,
            "validation_run_id": validation_run_id,
        }
        self._ops: list[PatchOp] = []
        self.redirected: dict[str, str] = {}
        handler = {
            UpdateAction.ENRICH_LEXICAL: self._enrich_lexical,
            UpdateAction.LINK: self._link,
            UpdateAction.LINK_RELATION: self._link_relation,
            UpdateAction.ENRICH_DESCRIPTION: self._enrich_description,
            UpdateAction.ENRICH_CLAIM: self._enrich_claim,
            UpdateAction.CREATE_PROVISIONAL: self._create_provisional,
            UpdateAction.MERGE_LOCAL: self._merge_local,
            UpdateAction.ATTACH_EVIDENCE: self._attach_evidence,
        }[proposal.action]
        all_evidence = evidence + [e for e in extra if e.evidence_id not in {x.evidence_id for x in evidence}]
        self._provenance(all_evidence)
        target_after = handler(proposal, all_evidence)
        assert_patch_local_only(self._ops)
        return BuiltPatch(
            ops=self._ops,
            target_ref_after=target_after,
            read_keys=read_keys_for(proposal),
            evidence=all_evidence,
            merged_duplicate_proposal_ids=merged_ids if proposal.action is not UpdateAction.MERGE_LOCAL else [],
            redirected_refs=dict(self.redirected),
        )

    # -------------------------------------------------------------- helpers

    def _visible(self, key: NodeKey) -> bool:
        return self.state.has_visible_node(key)

    def _require_concept(self, ref: Ref, role: str, *, follow_redirects: bool = True) -> NodeKey:
        """The live concept node `ref` stands for. Paper §2: retired identifiers resolve through
        MERGE redirects, so a proposal decided before a merge lands on the surviving concept."""
        if ref.kind not in (RefKind.MESH_RECORD, RefKind.LOCAL_CONCEPT):
            raise PatchInvalid([f"{role}_NOT_A_CONCEPT"], ref=ref.key())
        if self.state.concept_visible(ref):
            return node_key_for(ref)
        resolved = self.state.resolve_concept_key(ref) if follow_redirects else None
        if resolved is None:
            raise PatchConflict([f"{role}_NOT_IN_GRAPH"], ref=ref.key())
        self.redirected[ref.key()] = resolved.id
        return resolved

    def _resolved_ref(self, ref: Ref, key: NodeKey) -> Ref:
        return ref if key.id == ref.id else Ref(kind=RefKind.LOCAL_CONCEPT, id=key.id)

    def _add(self, op: str, *, node: NodeKey | None = None, edge: EdgeKey | None = None, props: dict | None = None):
        self._ops.append(PatchOp(op=op, node=node, edge=edge, props=props or {}))

    def _local(self, **props: Any) -> dict[str, Any]:
        return {**self._prov, "record_status": ACTIVE, **props}

    def _edge(self, etype: EdgeType, source: NodeKey, target: NodeKey, **props: Any) -> None:
        self._add("UPSERT_EDGE", edge=EdgeKey(type=etype, source=source, target=target), props=self._local(**props))

    def _provenance(self, evidence: Sequence[EvidenceRecord]) -> None:
        for e in evidence:
            src = NodeKey(label=NodeLabel.SOURCE, id=e.source.source_id)
            dv = NodeKey(label=NodeLabel.DOCUMENT_VERSION, id=e.document_version_id)
            ev = NodeKey(label=NodeLabel.EVIDENCE, id=e.evidence_id)
            self._add("ENSURE_NODE", node=src, props={
                "source_id": e.source.source_id, "trust_tier": e.source.trust_tier,
                "source_cluster_id": e.source.source_cluster_id, "license_policy": e.source.license_policy})
            self._add("ENSURE_NODE", node=dv, props={
                "document_version_id": e.document_version_id, "document_id": e.version.document_id,
                "source_id": e.version.source_id, "language": e.version.language,
                "validity_status": e.version.status})
            # Offsets + hash only: the quote itself stays in object storage (licence decision D10).
            self._add("ENSURE_NODE", node=ev, props={
                "evidence_id": e.evidence_id, "document_version_id": e.document_version_id,
                "start_char": e.start_char, "end_char": e.end_char, "quote_hash": e.quote_hash,
                "offset_unit": "unicode_code_point", "validity_status": "CURRENT"})
            self._add("UPSERT_EDGE", edge=EdgeKey(type=EdgeType.PART_OF, source=ev, target=dv))
            self._add("UPSERT_EDGE", edge=EdgeKey(type=EdgeType.PUBLISHED_BY, source=dv, target=src))

    def _link_evidence(
        self, entity: NodeKey, evidence: Sequence[EvidenceRecord], stances: dict[str, str] | None = None
    ) -> None:
        stances = stances or {}
        for e in evidence:
            stance = stances.get(e.evidence_id, Stance.SUPPORTS.value)
            self._edge(_STANCE_EDGE.get(stance, EdgeType.SUPPORTED_BY),
                       entity, NodeKey(label=NodeLabel.EVIDENCE, id=e.evidence_id), stance=stance)

    def _create_or_reactivate(self, key: NodeKey, props: dict[str, Any], duplicate_code: str) -> None:
        existing = self.state.node(key)
        if existing is None:
            self._add("CREATE_NODE", node=key, props=props)
        elif existing.get("record_status") in VISIBLE_STATUSES:
            raise PatchConflict([duplicate_code], ref=key.id)
        else:
            # A rolled-back/retracted record re-proposed with new evidence: MERGE on the same ID.
            self._add("SET_NODE_PROPS", node=key, props=props)

    def _visible_terms(self, surface_norm: str, language: str) -> list[tuple[NodeKey, dict[str, Any]]]:
        return [
            (k, p)
            for k, p in self.state.iter_nodes(NodeLabel.LEXICAL_TERM)
            if p.get("surface_norm") == surface_norm and p.get("language") == language
            and p.get("record_status") in VISIBLE_STATUSES
        ]

    def _concept_language(self, key: NodeKey) -> str | None:
        if key.label is NodeLabel.LOCAL_CONCEPT:
            return (self.state.node(key) or {}).get("language")
        return None

    def _check_scope(self, language: str | None, concept: NodeKey, role: str) -> None:
        """local-layer-design.md §4: MeSH from vi/zh, local concepts only from their own language."""
        ref = ref_for(concept)
        if ref is None or not concept_pair_allowed(language, ref, self._concept_language(concept)):
            raise PatchInvalid(["LANGUAGE_PAIR_NOT_ALLOWED"], role=role, language=language, concept=concept.id,
                               concept_language=self._concept_language(concept))

    def _alias_props(self, target: NodeKey, language: str, **props: Any) -> dict[str, Any]:
        ref = ref_for(target)
        return {"info_kind": InformationKind.ALIAS.value, "language": language,
                "target_ref": ref.model_dump(mode="json") if ref else None, **props}

    def _denotes(self, term: NodeKey, target: NodeKey) -> bool:
        props = self.state.edge(EdgeKey(type=EdgeType.DENOTES, source=term, target=target))
        return props is not None and props.get("record_status") in VISIBLE_STATUSES

    # -------------------------------------------------------------- actions

    def _enrich_lexical(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        target = self._require_concept(p.target_ref, "TARGET")  # type: ignore[arg-type]
        self._check_mapping(pl["mapping_type"])
        self._check_scope(pl["language"], target, "TARGET")
        existing = self._visible_terms(pl["surface_norm"], pl["language"])
        if any(self._denotes(k, target) for k, _ in existing):
            raise PatchConflict(["DUPLICATE_IN_GRAPH"])
        if existing:
            # A term with this surface appeared since the decision: the change is now a LINK
            # (polysemy needs review), so the proposal has to be re-decided.
            raise PatchConflict(["LEXICAL_TERM_NOW_EXISTS"], term_ids=sorted(k.id for k, _ in existing))
        term = NodeKey(label=NodeLabel.LEXICAL_TERM, id=local_term_id(pl["surface_norm"], pl["language"]))
        ev_ids = sorted({e.evidence_id for e in evidence})
        self._create_or_reactivate(term, self._local(
            surface=pl["surface"], surface_norm=pl["surface_norm"], language=pl["language"],
            term_type=pl["term_type"], status="ACCEPTED", evidence_ids=ev_ids), "DUPLICATE_IN_GRAPH")
        # The alias object = this term + its DENOTES edge to the concept (target_ref).
        self._edge(EdgeType.DENOTES, term, target, **self._alias_props(
            target, pl["language"], mapping_type=pl["mapping_type"], mapping_status="ACCEPTED", evidence_ids=ev_ids))
        self._link_evidence(term, evidence)
        return Ref(kind=RefKind.LEXICAL_TERM, id=term.id)

    def _link(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        target = self._require_concept(p.target_ref, "TARGET")  # type: ignore[arg-type]
        self._check_mapping(pl["mapping_type"])
        term = NodeKey(label=NodeLabel.LEXICAL_TERM, id=pl["term_id"])
        props = self.state.node(term)
        if props is None or props.get("record_status") not in VISIBLE_STATUSES:
            raise PatchConflict(["TERM_NOT_IN_GRAPH"], term_id=term.id)
        if props.get("surface_norm") != pl["surface_norm"] or props.get("language") != pl["language"]:
            raise PatchInvalid(["TERM_SURFACE_MISMATCH"], term_id=term.id)
        self._check_scope(pl["language"], target, "TARGET")
        if self._denotes(term, target):
            raise PatchConflict(["DUPLICATE_IN_GRAPH"])
        ev_ids = sorted({e.evidence_id for e in evidence})
        self._edge(EdgeType.DENOTES, term, target, **self._alias_props(
            target, pl["language"], mapping_type=pl["mapping_type"], mapping_status="ACCEPTED", evidence_ids=ev_ids))
        self._add("SET_NODE_PROPS", node=term,
                  props={"evidence_ids": sorted(set(props.get("evidence_ids", [])) | set(ev_ids))})
        self._link_evidence(term, evidence)
        return Ref(kind=RefKind.LEXICAL_TERM, id=term.id)

    def _enrich_description(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        assert p.target_ref is not None
        target = self._require_concept(p.target_ref, "TARGET")
        target_ref = self._resolved_ref(p.target_ref, target)
        self._check_scope(pl["language"], target, "TARGET")
        if pl["content_hash"] != description_content_hash(pl["text"]):
            raise PatchInvalid(["CONTENT_HASH_MISMATCH"])
        for _, d in self.state.iter_nodes(NodeLabel.DESCRIPTION):
            if (
                d.get("record_status") in VISIBLE_STATUSES
                and d.get("target_ref") == target_ref.model_dump(mode="json")
                and d.get("language") == pl["language"]
                and d.get("description_type") == pl["description_type"]
                and d.get("content_hash") == pl["content_hash"]
            ):
                raise PatchConflict(["DUPLICATE_IN_GRAPH"])
        desc = NodeKey(label=NodeLabel.DESCRIPTION, id=description_id_for(p.proposal_id))
        self._create_or_reactivate(desc, self._local(
            info_kind=InformationKind.DESCRIPTION.value,
            text=pl["text"], content_hash=pl["content_hash"], language=pl["language"],
            description_type=pl["description_type"], target_ref=target_ref.model_dump(mode="json"),
            validation_status=p.status.value, evidence_ids=sorted({e.evidence_id for e in evidence})),
            "DUPLICATE_IN_GRAPH")
        self._edge(EdgeType.DESCRIBES, desc, target)
        self._link_evidence(desc, evidence)
        return Ref(kind=RefKind.DESCRIPTION, id=desc.id)

    def _enrich_claim(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        subject_ref, object_ref = Ref.model_validate(pl["subject_ref"]), Ref.model_validate(pl["object_ref"])
        subject = self._require_concept(subject_ref, "CLAIM_SUBJECT")
        obj = self._require_concept(object_ref, "CLAIM_OBJECT")
        subject_ref, object_ref = self._resolved_ref(subject_ref, subject), self._resolved_ref(object_ref, obj)
        self._check_scope(pl["language"], subject, "CLAIM_SUBJECT")
        self._check_scope(pl["language"], obj, "CLAIM_OBJECT")
        if pl["qualifiers_hash"] != qualifiers_hash(pl.get("qualifiers", [])):
            raise PatchInvalid(["QUALIFIERS_HASH_MISMATCH"])
        conflicting: set[str] = set(pl.get("conflicting_claim_ids", []))
        for key, c in self.state.iter_nodes(NodeLabel.MEDICAL_CLAIM):
            if c.get("record_status") not in VISIBLE_STATUSES:
                continue
            if (c.get("subject_ref"), c.get("predicate"), c.get("object_ref")) != (
                subject_ref.model_dump(mode="json"), pl["predicate"], object_ref.model_dump(mode="json")
            ) or c.get("qualifiers_hash") != pl["qualifiers_hash"]:
                continue
            if c.get("polarity") != pl["polarity"]:
                conflicting.add(key.id)  # §14.3: kept separate, linked for review
            elif c.get("modality", "ASSERTED") == pl["modality"]:
                raise PatchConflict(["DUPLICATE_IN_GRAPH"], claim_id=key.id)
        claim = NodeKey(label=NodeLabel.MEDICAL_CLAIM, id=claim_id_for(p.proposal_id))
        stances = {k: str(v) for k, v in pl.get("evidence_stances", {}).items()}
        self._create_or_reactivate(claim, self._local(
            info_kind=InformationKind.CLAIM.value, language=pl["language"],
            subject_ref=subject_ref.model_dump(mode="json"), predicate=pl["predicate"],
            object_ref=object_ref.model_dump(mode="json"), polarity=pl["polarity"], modality=pl["modality"],
            statement_kind=pl["statement_kind"], author_stance=pl["author_stance"], attribution=pl["attribution"],
            qualifiers=pl.get("qualifiers", []), qualifiers_hash=pl["qualifiers_hash"],
            epistemic_status=pl.get("epistemic_status", "SOURCE_REPORTED"), validation_status=p.status.value,
            evidence_ids=sorted({e.evidence_id for e in evidence})), "DUPLICATE_IN_GRAPH")
        self._edge(EdgeType.ABOUT_SUBJECT, claim, subject)
        self._edge(EdgeType.ABOUT_OBJECT, claim, obj)
        self._link_evidence(claim, evidence, stances)
        for etype, ids in ((EdgeType.POTENTIALLY_RELATED, pl.get("related_claim_ids", [])),
                           (EdgeType.POTENTIALLY_CONFLICTING, sorted(conflicting))):
            for other in ids:
                other_key = NodeKey(label=NodeLabel.MEDICAL_CLAIM, id=other)
                if self._visible(other_key) and other_key != claim:
                    self._edge(etype, claim, other_key, status="STAGING")
        return Ref(kind=RefKind.MEDICAL_CLAIM, id=claim.id)

    def _create_provisional(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        if p.target_ref is not None:
            raise PatchInvalid(["CREATE_PROVISIONAL_WITH_TARGET"])
        if pl["source_mapping_type"] in {t.value for t in RESOLVABLE_MAPPING_TYPES}:
            raise PatchInvalid(["EXACT_MAPPING_MUST_NOT_CREATE_CONCEPT"])
        if scope_language(pl["language"]) is None:
            # Local concepts are created from vi or zh sources; EN is the official MeSH side.
            raise PatchInvalid(["LOCAL_CONCEPT_LANGUAGE_NOT_ALLOWED"], language=pl["language"])
        label_norm = normalize_surface(pl["preferred_label"])
        expected_id = local_concept_id_from_key(provisional_dedup_key(label_norm, Language(pl["language"]), pl["entity_type"]))
        if pl["proposed_local_concept_id"] != expected_id or pl["label_norm"] != label_norm:
            # Module 4 contract: the ID is deterministic so dependents can reference it before apply.
            raise PatchInvalid(["PROVISIONAL_ID_NOT_DETERMINISTIC"])
        lc = NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=pl["proposed_local_concept_id"])
        ev_ids = sorted({e.evidence_id for e in evidence})
        term = NodeKey(label=NodeLabel.LEXICAL_TERM, id=local_term_id(label_norm, pl["language"]))
        # MeSH-compatible local record (Record -> Concepts[] -> Terms[]); no NLM UI, no tree number.
        self._create_or_reactivate(lc, self._local(
            preferred_label=pl["preferred_label"], label_norm=label_norm, language=pl["language"],
            entity_type=pl["entity_type"], status="PROVISIONAL", source_mapping_type=pl["source_mapping_type"],
            evidence_ids=ev_ids, **initial_local_record_props(
                preferred_label=pl["preferred_label"], language=pl["language"], label_term_id=term.id)),
            "DUPLICATE_IN_GRAPH")
        # The concept's own label (identity, not an alignment): EXACT by construction, still provisional.
        term_props = self.state.node(term)
        if term_props is None or term_props.get("record_status") not in VISIBLE_STATUSES:
            self._create_or_reactivate(term, self._local(
                surface=pl["preferred_label"], surface_norm=label_norm, language=pl["language"],
                term_type="PREFERRED_LABEL", status="PROVISIONAL", evidence_ids=ev_ids), "DUPLICATE_IN_GRAPH")
        else:
            self._add("SET_NODE_PROPS", node=term,
                      props={"evidence_ids": sorted(set(term_props.get("evidence_ids", [])) | set(ev_ids))})
        self._edge(EdgeType.DENOTES, term, lc, mapping_type=MappingType.EXACT.value, mapping_status="PROVISIONAL",
                   basis="PROVISIONAL_LABEL_IDENTITY", evidence_ids=ev_ids)
        self._link_evidence(lc, evidence)
        self._link_evidence(term, evidence)
        # Unconfirmed candidates stay CANDIDATE_MATCH, never DENOTES (§9.2 rule 4, §14.2); only to
        # MeSH or to local concepts of the same language.
        for cand in pl.get("candidate_mappings", []):
            try:
                ref = concept_ref_from_uri(cand["target_uri"])
            except ValueError:
                continue
            if (
                self.state.concept_visible(ref)
                and ref.id != lc.id
                and concept_pair_allowed(pl["language"], ref, self._concept_language(node_key_for(ref)))
            ):
                self._edge(EdgeType.CANDIDATE_MATCH, lc, node_key_for(ref), status="UNCONFIRMED",
                           score=cand.get("retrieval_score"), semantic_relation=cand["semantic_relation"],
                           method=cand["method"])
        return Ref(kind=RefKind.LOCAL_CONCEPT, id=lc.id)

    def _merge_local(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        survivor_ref, merged_ref = Ref.model_validate(pl["survivor_ref"]), Ref.model_validate(pl["merged_ref"])
        if survivor_ref == merged_ref:
            raise PatchInvalid(["MERGE_SELF"])
        survivor = self._require_concept(survivor_ref, "MERGE_SURVIVOR")
        survivor_ref = self._resolved_ref(survivor_ref, survivor)
        merged = self._require_concept(merged_ref, "MERGE_MERGED", follow_redirects=False)
        if survivor == merged:
            raise PatchConflict(["MERGE_ALREADY_DONE"], ref=merged_ref.key())
        if not local_pair_allowed(self._concept_language(survivor), self._concept_language(merged)):
            # Dedup/merge of local concepts only within one language (local-layer-design.md §5).
            raise PatchInvalid(["MERGE_ACROSS_LANGUAGES"], survivor=survivor.id, merged=merged.id)
        ev_ids = sorted({e.evidence_id for e in evidence})
        self._add("SET_NODE_PROPS", node=merged, props={
            "record_status": RecordStatus.MERGED.value, "merged_into": survivor.id, "merged_by_proposal_id": p.proposal_id})
        self._edge(EdgeType.SUPERSEDED_BY, merged, survivor, evidence_ids=ev_ids, semantic_relation=pl["semantic_relation"],
                   basis_alignment_run_id=pl["basis_alignment_run_id"])
        # Move references with a log: the old edge stays (MERGED), a new one points to the survivor.
        for ekey, eprops in list(self.state.iter_edges(types=_REFERENCING_EDGES, target=merged)):
            if eprops.get("record_status") not in VISIBLE_STATUSES:
                continue
            self._add("SET_EDGE_PROPS", edge=ekey, props={"record_status": RecordStatus.MERGED.value,
                                                           "redirected_to": survivor.id})
            carried = {k: v for k, v in eprops.items()
                       if k in ("mapping_type", "mapping_status", "basis", "evidence_ids", "info_kind", "language")}
            if eprops.get("target_ref") is not None:
                carried["target_ref"] = survivor_ref.model_dump(mode="json")
            self._edge(ekey.type, ekey.source, survivor, redirected_from=merged.id, **carried)
            src = self.state.node(ekey.source) or {}
            merged_json = merged_ref.model_dump(mode="json")
            survivor_json = survivor_ref.model_dump(mode="json")
            if ekey.type is EdgeType.DESCRIBES and src.get("target_ref") == merged_json:
                self._add("SET_NODE_PROPS", node=ekey.source, props={"target_ref": survivor_json})
            elif ekey.type is EdgeType.ABOUT_SUBJECT and src.get("subject_ref") == merged_json:
                self._add("SET_NODE_PROPS", node=ekey.source, props={"subject_ref": survivor_json})
            elif ekey.type is EdgeType.ABOUT_OBJECT and src.get("object_ref") == merged_json:
                self._add("SET_NODE_PROPS", node=ekey.source, props={"object_ref": survivor_json})
        # Typed relations of the merged concept move with it (either end), with the same log.
        for direction in ("source", "target"):
            for ekey, eprops in list(self.state.iter_edges(types=[EdgeType.CONCEPT_RELATION], **{direction: merged})):
                if eprops.get("record_status") not in VISIBLE_STATUSES:
                    continue
                self._add("SET_EDGE_PROPS", edge=ekey, props={"record_status": RecordStatus.MERGED.value,
                                                               "redirected_to": survivor.id})
                source, target = (survivor, ekey.target) if direction == "source" else (ekey.source, survivor)
                if source == target:
                    continue  # the relation was between the two merged concepts
                carried = {k: v for k, v in eprops.items() if k in ("relation", "evidence_ids", "basis_alignment_run_id")}
                self._edge(EdgeType.CONCEPT_RELATION, source, target, redirected_from=merged.id, **carried)
        return survivor_ref

    def _link_relation(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        """Paper §2: typed relation between two distinct concepts; never DENOTES, never a merge."""
        pl = p.payload
        if pl["relation"] not in ("BROADER", "NARROWER", "RELATED"):
            raise PatchInvalid(["RELATION_TYPE_NOT_ALLOWED"], relation=pl["relation"])
        source_ref = Ref.model_validate(pl["source_ref"])
        if source_ref.kind is not RefKind.LOCAL_CONCEPT:
            raise PatchInvalid(["RELATION_SOURCE_NOT_LOCAL"])
        assert p.target_ref is not None
        source = self._require_concept(source_ref, "RELATION_SOURCE")
        target = self._require_concept(p.target_ref, "TARGET")
        if source == target:
            raise PatchInvalid(["RELATION_BETWEEN_SAME_CONCEPT"])
        self._check_scope(self._source_language, source, "RELATION_SOURCE")
        self._check_scope(self._concept_language(source), target, "TARGET")
        existing = self.state.edge(EdgeKey(type=EdgeType.CONCEPT_RELATION, source=source, target=target))
        if existing is not None and existing.get("record_status") in VISIBLE_STATUSES:
            raise PatchConflict(["DUPLICATE_IN_GRAPH"])
        self._edge(EdgeType.CONCEPT_RELATION, source, target, relation=pl["relation"], mapping_status="ACCEPTED",
                   basis_alignment_run_id=pl["basis_alignment_run_id"], retrieval_score=pl.get("retrieval_score"),
                   evidence_ids=sorted({e.evidence_id for e in evidence}))
        return self._resolved_ref(source_ref, source)

    def _attach_evidence(self, p: UpdateProposal, evidence: list[EvidenceRecord]) -> Ref:
        pl = p.payload
        entity_ref = Ref.model_validate(pl["entity_ref"])
        if entity_ref.kind is RefKind.MESH_RECORD:
            raise PatchInvalid(["OFFICIAL_MESH_MUTATION"])
        entity = node_key_for(entity_ref)
        props = self.state.node(entity)
        if props is None or props.get("record_status") not in VISIBLE_STATUSES:
            raise PatchConflict(["ENTITY_NOT_IN_GRAPH"], ref=entity_ref.key())
        self._check_attach_scope(entity, props)
        have = set(props.get("evidence_ids", []))
        new = [e for e in evidence if e.evidence_id not in have]
        if not new:
            raise PatchConflict(["EVIDENCE_ALREADY_ATTACHED"])
        self._add("SET_NODE_PROPS", node=entity,
                  props={"evidence_ids": sorted(have | {e.evidence_id for e in new})})
        self._link_evidence(entity, new, {k: str(v) for k, v in pl.get("evidence_stances", {}).items()})
        return entity_ref

    def _check_attach_scope(self, entity: NodeKey, props: dict[str, Any]) -> None:
        """New evidence in the source language may only extend a record that language can reach."""
        language = self._source_language
        if entity.label is NodeLabel.LOCAL_CONCEPT:
            self._check_scope(language, entity, "ENTITY")
        elif entity.label in (NodeLabel.LEXICAL_TERM, NodeLabel.DESCRIPTION):
            if props.get("language") is not None and language is not None and props["language"] != language:
                raise PatchInvalid(["LANGUAGE_PAIR_NOT_ALLOWED"], role="ENTITY", language=language,
                                   entity=entity.id, entity_language=props["language"])
        elif entity.label is NodeLabel.MEDICAL_CLAIM:
            for field_name in ("subject_ref", "object_ref"):
                raw = props.get(field_name)
                if isinstance(raw, dict):
                    self._check_scope(language, node_key_for(Ref.model_validate(raw)), "CLAIM_ENDPOINT")

    @staticmethod
    def _check_mapping(mapping_type: str) -> None:
        if mapping_type not in {t.value for t in RESOLVABLE_MAPPING_TYPES}:
            raise PatchInvalid(["CANDIDATE_MATCH_UPGRADED_TO_EXACT"], mapping_type=mapping_type)


# ------------------------------------------------------------------ inverse


def inverse_patch(resolved: Sequence[PatchOp]) -> list[PatchOp]:
    """Exact undo of a committed patch, without deleting anything (§9.2 rule 6, §13.4).

    Created records are retired (`ROLLED_BACK`); overwritten props get their old values back.
    Shared provenance (Evidence/DocumentVersion/Source and their edges) is left in place.
    """
    out: list[PatchOp] = []
    for op in reversed(resolved):
        if op.op == "ENSURE_NODE":
            continue
        if op.edge is not None and op.edge.source.label in PROVENANCE_LABELS:
            continue
        if op.created:
            retire = {"record_status": RecordStatus.ROLLED_BACK.value}
            if op.node is not None:
                out.append(PatchOp(op="SET_NODE_PROPS", node=op.node, props=retire))
            else:
                out.append(PatchOp(op="SET_EDGE_PROPS", edge=op.edge, props=retire))
        elif op.before is not None:
            kind = "SET_NODE_PROPS" if op.node is not None else "SET_EDGE_PROPS"
            out.append(PatchOp(op=kind, node=op.node, edge=op.edge, props=dict(op.before)))
    return out
