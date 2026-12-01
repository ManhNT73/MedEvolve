"""Module 4 core: ExtractionResult 2.0 + AlignmentResult + KG snapshot -> UpdateProposals.

Input is Module 2's document-level `ExtractionResult` 2.0. Its assertion structure is kept, not
flattened: claim modality / statement kind / author stance / attribution and the list of qualifiers
(with `applies_to`) go into the claim payload and identity; evidence stance is read per record from
the evidence links.

Processing order per extraction result:
  1. mentions     -> LINK / ENRICH_LEXICAL / CREATE_PROVISIONAL (+ LINK_RELATION) / MERGE_LOCAL / review
  2. descriptions -> ENRICH_DESCRIPTION on the subject mention's resolved concept
  3. claims       -> ENRICH_CLAIM between resolved subject/object concepts

Paper alignment (§2):
  * BROADER / NARROWER / RELATED never link the mention to the aligned concept; the mention gets its
    own (provisional) concept and a LINK_RELATION typed relation to the aligned target.
  * A concept introduced by a pending CREATE_PROVISIONAL can be referenced directly: dependent
    proposals carry its deterministic ID and `depends_on` = the CREATE proposal. Module 5 validates
    them only after the CREATE is applied (dependency order); while it is deferred they are blocked.
  * Before proposing a new concept, the batch (`BatchContext`) is checked for equivalents: the same
    surface linked to an existing concept elsewhere in the batch, or the same label proposed with
    another entity type -> HUMAN_REVIEW instead of CREATE.

Guarantees:
  * Pure with respect to storage: reads the KG snapshot and ledger, writes nothing.
    `EnrichmentService` persists the result.
  * Replay-safe: each input item has a `decision_key`; if the ledger already holds
    proposals for it, they are returned instead of deciding again (§3.3 invariant).
  * `idempotency_key` is computed from stable fields only (§11.4), and
    `proposal_id` is derived from it.
  * Semantic dedup (§7.4) against the KG snapshot and against pending proposals.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from pydantic import BaseModel

from medevolve.domain.enums import (
    MUTATING_ACTIONS,
    RESOLVABLE_MAPPING_TYPES,
    TYPED_RELATION_MAPPING_TYPES,
    CandidateRelation,
    Language,
    MappingType,
    MentionStrategy,
    Polarity,
    ProposalStatus,
    ReasonCode,
    RefKind,
    ReviewFlag,
    RiskLevel,
    Stance,
    UpdateAction,
)
from medevolve.domain.errors import ContractViolation, StaleSnapshotError
from medevolve.domain.extraction import (
    claim_evidence,
    claim_stances,
    description_evidence,
    has_direct_support,
    link_stances,
    mention_term_types,
)
from medevolve.domain.hashing import local_concept_id_from_key, proposal_id_from_key, stable_hash
from medevolve.domain.local_layer import concept_pair_allowed, local_pair_allowed
from medevolve.domain.normalization import description_content_hash, normalize_surface, qualifiers_hash
from medevolve.domain.ports import KGSnapshotReader, ProposalLedger
from medevolve.domain.proposal import (
    AttachEvidencePayload,
    CandidateMapping,
    ClaimQualifier,
    CreateProvisionalPayload,
    DecisionTrace,
    EnrichClaimPayload,
    EnrichDescriptionPayload,
    EnrichLexicalPayload,
    LinkPayload,
    LinkRelationPayload,
    MergeLocalPayload,
    NonMutatingPayload,
    ProposalModelMetadata,
    UpdateProposal,
)
from medevolve.domain.refs import Ref, concept_ref_from_uri, mention_ref
from medevolve.domain.schemas import (
    AlignmentResult,
    ClaimCandidate,
    DescriptionCandidate,
    ExtractionResult,
    Mention,
)
from medevolve.enrichment import deduplicator as dd
from medevolve.enrichment.agent import (
    AgentFailed,
    ConceptRequest,
    LLMEnrichmentAgent,
    enforce_concept_invariants,
    open_creates,
)
from medevolve.enrichment.decision_policy import DecisionPolicy

ItemKind = Literal["MENTION", "DESCRIPTION", "CLAIM"]


_DEAD = frozenset({ProposalStatus.REJECTED, ProposalStatus.REJECTED_BY_HUMAN, ProposalStatus.MANUAL_RECOVERY})


class _MentionDeferred(Exception):
    """The mention cannot be decided now (agent failed with on_failure=FAIL): leave it pending."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------ results


@dataclass(frozen=True)
class PendingItem:
    """An input item that cannot be decided yet (e.g. its alignment has not arrived)."""

    item_kind: ItemKind
    item_id: str
    reason: str


@dataclass
class EnrichmentRunResult:
    extraction_run_id: str
    kg_revision: int
    mesh_snapshot_id: str
    new_proposals: list[UpdateProposal] = field(default_factory=list)
    replayed_proposals: list[UpdateProposal] = field(default_factory=list)
    pending_items: list[PendingItem] = field(default_factory=list)

    @property
    def proposals(self) -> list[UpdateProposal]:
        return [*self.new_proposals, *self.replayed_proposals]


@dataclass(frozen=True)
class MentionResolution:
    """Which concept a mention denotes, and the proposals that must be applied first.

    * concept in the snapshot                             -> (concept, ())
    * concept introduced by a pending CREATE_PROVISIONAL  -> (its deterministic ID, (create id,))
    * no concept (review, rejected create, ...)           -> (None, what it waits on)
    """

    concept_ref: Ref | None
    depends_on: tuple[str, ...] = ()

    def signature(self) -> dict[str, Any]:
        # A known concept identifies the decision on its own: once the CREATE it waited on is
        # applied, the same dependent proposal is replayed instead of being decided again.
        if self.concept_ref is not None:
            return {"concept": self.concept_ref.key()}
        return {"concept": None, "depends_on": sorted(self.depends_on)}


@dataclass(frozen=True)
class BatchContext:
    """What the other items of the current batch say about surfaces/labels (paper §2: before a new
    concept is proposed, other candidates of the current batch are checked for equivalents)."""

    # (surface_norm, language) -> concepts some mention of the batch was EXACT/SYNONYM-aligned to.
    equivalents: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)
    # (label_norm, language) -> entity types of mentions the policy would turn into a new concept.
    provisional_types: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, items: list[tuple[ExtractionResult, list[AlignmentResult]]], policy: DecisionPolicy) -> BatchContext:
        equivalents: dict[tuple[str, str], set[str]] = defaultdict(set)
        types: dict[tuple[str, str], set[str]] = defaultdict(set)
        for extraction, alignments in items:
            by_mention = {a.mention_id: a for a in alignments}
            for mention in extraction.mentions:
                a = by_mention.get(mention.mention_id)
                if a is None:
                    continue
                key = (normalize_surface(mention.surface), str(extraction.language))
                if a.mapping_type in RESOLVABLE_MAPPING_TYPES and a.target_ref is not None:
                    equivalents[key].add(a.target_ref.key())
                elif policy.mention_strategy(a).strategy is MentionStrategy.CREATE_PROVISIONAL:
                    types[key].add(mention.entity_type)
        return cls({k: frozenset(v) for k, v in equivalents.items()},
                   {k: frozenset(v) for k, v in types.items()})

    def for_label(self, label_norm: str, language: str, entity_type: str) -> dict[str, list[str]]:
        key = (label_norm, language)
        return {
            "equivalent_concepts": sorted(self.equivalents.get(key, frozenset())),
            "other_entity_types": sorted(self.provisional_types.get(key, frozenset()) - {entity_type}),
        }


# ------------------------------------------------------------ internal state


@dataclass
class _Spec:
    """Everything needed to build one proposal."""

    decision_key: str
    item_kind: ItemKind
    action: UpdateAction
    subject_ref: Ref
    target_ref: Ref | None
    payload: BaseModel
    evidence_ids: list[str]
    alignment_run_id: str | None
    rule_id: str
    reason_codes: list[str]
    features: dict[str, Any]
    dedup_key: str | None = None
    depends_on: list[str] = field(default_factory=list)
    supersedes: list[str] = field(default_factory=list)
    review_flags: list[str] = field(default_factory=list)
    risk_hint: RiskLevel | None = None


@dataclass
class _ItemCtx:
    """Fields shared by all proposals produced for one input item."""

    item_kind: ItemKind
    subject_ref: Ref
    decision_key: str
    evidence_ids: list[str]
    rule_id: str
    alignment_run_id: str | None = None
    reason_codes: tuple[str, ...] = ()
    review_flags: tuple[str, ...] = ()
    features: dict[str, Any] = field(default_factory=dict)
    supersedes: tuple[str, ...] = ()
    # Stance of each cited span towards this item (Module 2 evidence links); mentions: SUPPORTS.
    stances: dict[str, Stance] = field(default_factory=dict)

    def spec(
        self,
        action: UpdateAction,
        payload: BaseModel,
        *,
        target_ref: Ref | None = None,
        reason_codes: tuple[str, ...] | list[str] = (),
        dedup_key: str | None = None,
        review_flags: tuple[str, ...] | list[str] = (),
        risk_hint: RiskLevel | None = None,
        features: dict[str, Any] | None = None,
        depends_on: tuple[str, ...] | list[str] = (),
        evidence_ids: list[str] | None = None,
    ) -> _Spec:
        return _Spec(
            decision_key=self.decision_key,
            item_kind=self.item_kind,
            action=action,
            subject_ref=self.subject_ref,
            target_ref=target_ref,
            payload=payload,
            evidence_ids=list(self.evidence_ids if evidence_ids is None else evidence_ids),
            alignment_run_id=self.alignment_run_id,
            rule_id=self.rule_id,
            reason_codes=[*self.reason_codes, *reason_codes],
            features={**self.features, **(features or {})},
            dedup_key=dedup_key,
            depends_on=list(depends_on),
            supersedes=list(self.supersedes),
            review_flags=[*self.review_flags, *review_flags],
            risk_hint=risk_hint,
        )


class _Run:
    """Per-call state: one fixed KG snapshot + a batch-local overlay of the ledger."""

    def __init__(
        self,
        extraction: ExtractionResult,
        alignments: dict[str, AlignmentResult],
        kg: KGSnapshotReader,
        ledger: ProposalLedger,
        batch: BatchContext | None = None,
    ):
        self.batch = batch or BatchContext()
        self.extraction = extraction
        self.language = Language(extraction.language)
        self.term_types = mention_term_types(extraction)
        self.alignments = alignments
        self.kg = kg
        self.ledger = ledger
        self.spans = {s.evidence_id: s for s in extraction.evidence_spans}
        self.resolutions: dict[str, MentionResolution] = {}
        self.result = EnrichmentRunResult(
            extraction_run_id=extraction.extraction_run_id,
            kg_revision=kg.revision,
            mesh_snapshot_id=kg.mesh_snapshot_id,
        )
        self._by_idem: dict[str, UpdateProposal] = {}
        self._by_dedup: dict[str, UpdateProposal] = {}
        self._by_decision: dict[str, list[UpdateProposal]] = defaultdict(list)
        self._replayed_ids: set[str] = set()

    def fingerprints(self, evidence_ids: list[str]) -> list[str]:
        return sorted(f"{e}:{self.spans[e].quote_hash}" for e in set(evidence_ids))

    def by_idempotency(self, key: str) -> UpdateProposal | None:
        return self._by_idem.get(key) or self.ledger.get_by_idempotency_key(key)

    def pending_duplicate(self, dedup_key: str) -> UpdateProposal | None:
        return self._by_dedup.get(dedup_key) or self.ledger.find_open_by_dedup_key(dedup_key)

    def replay(self, decision_key: str) -> list[UpdateProposal] | None:
        if decision_key in self._by_decision:
            return list(self._by_decision[decision_key])
        stored = self.ledger.find_by_decision_key(decision_key)
        if not stored:
            return None
        for p in stored:
            self.note_replayed(p)
        return stored

    def note_replayed(self, proposal: UpdateProposal) -> None:
        if proposal.idempotency_key in self._by_idem or proposal.proposal_id in self._replayed_ids:
            return
        self._replayed_ids.add(proposal.proposal_id)
        self.result.replayed_proposals.append(proposal)

    def lookup(self, proposal_id: str) -> UpdateProposal | None:
        for p in self._by_idem.values():
            if p.proposal_id == proposal_id:
                return p
        get = getattr(self.ledger, "get", None)
        return get(proposal_id) if get else None

    def register(self, proposal: UpdateProposal) -> None:
        self._by_idem[proposal.idempotency_key] = proposal
        self._by_decision[proposal.decision_key].append(proposal)
        if proposal.dedup_key:
            self._by_dedup.setdefault(proposal.dedup_key, proposal)
        self.result.new_proposals.append(proposal)

    def add_pending(self, item_kind: ItemKind, item_id: str, reason: str) -> None:
        self.result.pending_items.append(PendingItem(item_kind, item_id, reason))


# ---------------------------------------------------------------- helpers


def concept_ref_from_key(key: str) -> Ref:
    """Inverse of `Ref.key()` for concept refs ("MESH_RECORD:mesh:X" / "LOCAL_CONCEPT:MEDE:LC:...")."""
    return concept_ref_from_uri(key.split(":", 1)[1])


def _candidate_mappings(alignment: AlignmentResult) -> list[CandidateMapping]:
    return [
        CandidateMapping(
            target_uri=c.target_uri,
            semantic_relation=c.semantic_relation,
            retrieval_score=c.retrieval_score,
            method=c.method,
        )
        for c in sorted(alignment.candidates, key=lambda c: c.target_uri)
    ]


def _alignment_features(alignment: AlignmentResult) -> dict[str, Any]:
    """Logged for later policy comparison (§7.3). Never used as a probability."""
    scores = [c.retrieval_score for c in alignment.candidates if c.retrieval_score is not None]
    selected = next((c for c in alignment.candidates if c.target_uri == alignment.selected_target_uri), None)
    return {
        "mapping_type": alignment.mapping_type.value,
        "n_candidates": len(alignment.candidates),
        "top_retrieval_score": max(scores) if scores else None,
        "selected_retrieval_score": selected.retrieval_score if selected else None,
        "alignment_requires_review": alignment.requires_review,
        "retrieval_methods": sorted(set(alignment.retrieval_methods)),
    }


# --------------------------------------------------------------- generator


class ProposalGenerator:
    def __init__(self, policy: DecisionPolicy, *, agent: LLMEnrichmentAgent | None = None):
        self.policy = policy
        self.config = policy.config
        self.agent = agent
        # The agent's identity (model, prompt hash, ...) is part of every decision/idempotency key, so a
        # rule-based and an agentic run never replay each other's decisions.
        self._config_hash = (
            self.config.config_hash() if agent is None
            else stable_hash({"config": self.config.config_hash(), "agent": agent.identity()})
        )

    # ------------------------------------------------------------ entry

    def generate(
        self,
        extraction: ExtractionResult,
        alignments: list[AlignmentResult],
        kg: KGSnapshotReader,
        ledger: ProposalLedger,
        *,
        batch: BatchContext | None = None,
    ) -> EnrichmentRunResult:
        if batch is None:
            batch = BatchContext.build([(extraction, alignments)], self.policy)
        run = _Run(extraction, self._index_alignments(extraction, alignments, kg), kg, ledger, batch)
        for mention in extraction.mentions:
            self._process_mention(run, mention)
        for description in extraction.descriptions:
            self._process_description(run, description)
        for claim in extraction.claims:
            self._process_claim(run, claim)
        return run.result

    @staticmethod
    def _index_alignments(
        extraction: ExtractionResult, alignments: list[AlignmentResult], kg: KGSnapshotReader
    ) -> dict[str, AlignmentResult]:
        mention_ids = {m.mention_id for m in extraction.mentions}
        by_mention: dict[str, AlignmentResult] = {}
        for a in alignments:
            if a.mention_id not in mention_ids:
                raise ContractViolation(
                    f"alignment {a.alignment_run_id} is for mention {a.mention_id}, "
                    f"not in extraction {extraction.extraction_run_id}"
                )
            if a.mention_id in by_mention:
                raise ContractViolation(f"more than one alignment for mention {a.mention_id}")
            if a.kg_revision > kg.revision:
                raise StaleSnapshotError(
                    f"alignment {a.alignment_run_id} saw KG r{a.kg_revision}, snapshot is r{kg.revision}; reload snapshot"
                )
            by_mention[a.mention_id] = a
        return by_mention

    def _decision_key(
        self,
        run: _Run,
        item_kind: ItemKind,
        item_id: str,
        evidence_ids: list[str],
        *,
        alignment_run_ids: tuple[str, ...] = (),
        resolution: Any = None,
        batch: Any = None,
    ) -> str:
        return stable_hash(
            {
                "item_kind": item_kind,
                "batch": batch,
                "item_id": item_id,
                "extraction_run_id": run.extraction.extraction_run_id,
                "document_version_id": run.extraction.document_version_id,
                "alignment_run_ids": sorted(alignment_run_ids),
                "evidence": run.fingerprints(evidence_ids),
                "resolution": resolution,
                "policy_version": self.config.policy_version,
                "config_hash": self._config_hash,
            }
        )

    # ------------------------------------------------------------ emit

    def _emit(self, run: _Run, spec: _Spec, *, check_pending: bool = False) -> UpdateProposal:
        payload_json = spec.payload.model_dump(mode="json")
        evidence_ids = sorted(set(spec.evidence_ids))
        idem = stable_hash(
            {
                "action": spec.action.value,
                "subject": spec.subject_ref.key(),
                "target": spec.target_ref.key() if spec.target_ref else None,
                "payload": payload_json,
                "evidence": run.fingerprints(evidence_ids),
                "policy_version": self.config.policy_version,
                "config_hash": self._config_hash,
            }
        )
        existing = run.by_idempotency(idem)
        if existing is not None:
            run.note_replayed(existing)
            return existing

        if check_pending and spec.dedup_key:
            duplicate = run.pending_duplicate(spec.dedup_key)
            if duplicate is not None:
                return self._emit(run, self._as_duplicate(spec, duplicate))

        proposal = UpdateProposal(
            proposal_id=proposal_id_from_key(idem),
            idempotency_key=idem,
            decision_key=spec.decision_key,
            dedup_key=spec.dedup_key if spec.action in MUTATING_ACTIONS else None,
            action=spec.action,
            subject_ref=spec.subject_ref,
            target_ref=spec.target_ref,
            payload=payload_json,
            evidence_ids=evidence_ids,
            document_version_id=run.extraction.document_version_id,
            extraction_run_id=run.extraction.extraction_run_id,
            alignment_run_id=spec.alignment_run_id,
            kg_revision_at_decision=run.kg.revision,
            mesh_snapshot_id=run.kg.mesh_snapshot_id,
            status=ProposalStatus.READY_FOR_VALIDATION,
            depends_on=sorted(set(spec.depends_on)),
            supersedes=sorted(set(spec.supersedes)),
            risk_hint=spec.risk_hint or self.policy.base_risk(spec.action),
            review_flags=sorted(set(spec.review_flags)),
            decision_trace=DecisionTrace(
                rule_id=spec.rule_id,
                reason_codes=list(dict.fromkeys(spec.reason_codes)),
                features=spec.features,
            ),
            model_metadata=ProposalModelMetadata(
                policy_name=self.policy.name,
                policy_version=self.config.policy_version,
                config_hash=self._config_hash,
                model_id=(spec.features.get("agent") or {}).get("model_id"),
                prompt_version=(spec.features.get("agent") or {}).get("prompt_version"),
            ),
        )
        run.register(proposal)
        return proposal

    @staticmethod
    def _as_duplicate(spec: _Spec, duplicate: UpdateProposal) -> _Spec:
        """Same change already pending: record a NO_OP pointing at it (no second write)."""
        return replace(
            spec,
            action=UpdateAction.NO_OP,
            target_ref=duplicate.target_ref,
            payload=NonMutatingPayload(
                item_kind=spec.item_kind,
                reason_detail=f"Identical {duplicate.action.value} change is already in the ledger.",
                duplicate_of_proposal_id=duplicate.proposal_id,
                additional_evidence_ids=sorted(set(spec.evidence_ids) - set(duplicate.evidence_ids)),
            ),
            dedup_key=None,
            reason_codes=[*spec.reason_codes, ReasonCode.DUPLICATE_OF_PENDING_PROPOSAL],
            review_flags=[],
            depends_on=[],
            risk_hint=RiskLevel.LOW,
            features={**spec.features, "duplicate_of": duplicate.proposal_id},
        )

    def _existing_entity(
        self,
        run: _Run,
        ctx: _ItemCtx,
        *,
        entity_ref: Ref,
        existing_evidence: frozenset[str],
        risk_if_new_evidence: RiskLevel,
        extra_flags: list[str] | None = None,
    ) -> UpdateProposal:
        """Content already in the KG: attach new evidence, or record NO_OP (§7.4)."""
        new_evidence = sorted(set(ctx.evidence_ids) - set(existing_evidence))
        if not new_evidence:
            return self._emit(
                run,
                ctx.spec(
                    UpdateAction.NO_OP,
                    NonMutatingPayload(
                        item_kind=ctx.item_kind,
                        reason_detail="Already represented in the KG with the same evidence.",
                        existing_entity_ref=entity_ref,
                    ),
                    target_ref=entity_ref,
                    reason_codes=[ReasonCode.ALREADY_REPRESENTED],
                    features={"kg_match": "EXISTS_SAME_EVIDENCE"},
                ),
            )
        stances = {e: ctx.stances.get(e, Stance.SUPPORTS) for e in new_evidence}
        flags = list(extra_flags or [])
        risk = risk_if_new_evidence
        if any(s is Stance.REFUTES for s in stances.values()):
            flags.append(ReviewFlag.POTENTIAL_CONFLICT)
            risk = RiskLevel.HIGH
        return self._emit(
            run,
            ctx.spec(
                UpdateAction.ATTACH_EVIDENCE,
                AttachEvidencePayload(entity_ref=entity_ref, new_evidence_ids=new_evidence, evidence_stances=stances),
                target_ref=entity_ref,
                reason_codes=[ReasonCode.NEW_EVIDENCE_FOR_EXISTING],
                dedup_key=dd.attach_dedup_key(entity_ref, new_evidence),
                review_flags=flags,
                risk_hint=risk,
                evidence_ids=new_evidence,
                features={"kg_match": "EXISTS_NEW_EVIDENCE"},
            ),
            check_pending=True,
        )

    def _superseded(self, run: _Run, subject: Ref, decision_key: str) -> tuple[str, ...]:
        """Earlier VERIFY_MORE decisions for this item that a new decision replaces."""
        return tuple(
            sorted(
                p.proposal_id
                for p in run.ledger.find_by_subject(subject)
                if p.decision_key != decision_key and p.action is UpdateAction.VERIFY_MORE
            )
        )

    # -------------------------------------------------------- mentions

    def _provisional_identity(self, run: _Run, mention: Mention) -> tuple[str, Ref]:
        key = dd.provisional_dedup_key(normalize_surface(mention.surface), run.language, mention.entity_type)
        return key, Ref(kind=RefKind.LOCAL_CONCEPT, id=local_concept_id_from_key(key))

    def _process_mention(self, run: _Run, mention: Mention) -> None:
        alignment = run.alignments.get(mention.mention_id)
        if alignment is None:
            run.add_pending("MENTION", mention.mention_id, "ALIGNMENT_MISSING")
            return
        key = self._decision_key(
            run, "MENTION", mention.mention_id, list(mention.evidence_ids), alignment_run_ids=(alignment.alignment_run_id,),
            batch=run.batch.for_label(normalize_surface(mention.surface), run.language.value, mention.entity_type),
        )
        proposals = run.replay(key)
        if proposals is None:
            try:
                proposals = self._decide_mention(run, mention, alignment, key)
            except _MentionDeferred as deferred:
                # Nothing stored under the decision key: the next run decides again. Its descriptions
                # and claims stay pending too (no resolution).
                run.add_pending("MENTION", mention.mention_id, deferred.reason)
                return
        run.resolutions[mention.mention_id] = self._resolve_mention(run, mention, alignment, proposals)

    def _resolve_mention(
        self, run: _Run, mention: Mention, alignment: AlignmentResult, proposals: list[UpdateProposal]
    ) -> MentionResolution:
        if any(p.action is UpdateAction.REJECT and ReasonCode.AGENT_NOT_A_CONCEPT in p.decision_trace.reason_codes
               for p in proposals):
            return MentionResolution(None)  # names no concept: nothing to wait for
        chosen = next((p for p in proposals if p.decision_trace.features.get("agent_concept")), None)
        if chosen is not None:
            # The agent identified the mention with an existing or pending local concept (SAME_AS).
            features = chosen.decision_trace.features
            ref = concept_ref_from_key(features["agent_concept"])
            if run.kg.concept_exists(ref):
                return MentionResolution(ref)
            introduced_by = features.get("agent_concept_introduced_by")
            create = run.lookup(introduced_by) if introduced_by else None
            if create is not None and create.status not in _DEAD:
                return MentionResolution(ref, (create.proposal_id,))
            return MentionResolution(None, tuple(sorted({p.proposal_id for p in proposals})))
        if alignment.mesh_snapshot_id == run.kg.mesh_snapshot_id:
            strategy = self.policy.mention_strategy(alignment).strategy
            target = alignment.target_ref
            if strategy is MentionStrategy.LINK_OR_ENRICH_LEXICAL and target and run.kg.concept_exists(target):
                return MentionResolution(target)
            if strategy is MentionStrategy.CREATE_PROVISIONAL:
                _, lc_ref = self._provisional_identity(run, mention)
                if run.kg.concept_exists(lc_ref):
                    return MentionResolution(lc_ref)
                create = self._pending_create(run, proposals, lc_ref)
                if create is not None:
                    # Paper §2: the concept is introduced by another proposal -> reference it and
                    # depend on that proposal (dependency order) instead of waiting for a re-run.
                    return MentionResolution(lc_ref, (create.proposal_id,))
        waits_on = {p.payload.get("duplicate_of_proposal_id") or p.proposal_id for p in proposals}
        return MentionResolution(None, tuple(sorted(waits_on)))

    @staticmethod
    def _pending_create(run: _Run, proposals: list[UpdateProposal], lc_ref: Ref) -> UpdateProposal | None:
        """The live CREATE_PROVISIONAL that introduces `lc_ref` (directly or via a NO_OP duplicate)."""
        dead = _DEAD
        for p in proposals:
            candidate: UpdateProposal | None = p
            if p.action is UpdateAction.NO_OP and p.payload.get("duplicate_of_proposal_id"):
                candidate = run.lookup(p.payload["duplicate_of_proposal_id"])
            if (
                candidate is not None
                and candidate.action is UpdateAction.CREATE_PROVISIONAL
                and candidate.payload.get("proposed_local_concept_id") == lc_ref.id
                and candidate.status not in dead
            ):
                return candidate
        return None

    def _decide_mention(
        self, run: _Run, mention: Mention, alignment: AlignmentResult, key: str
    ) -> list[UpdateProposal]:
        features = _alignment_features(alignment)
        if alignment.mesh_snapshot_id != run.kg.mesh_snapshot_id:
            ctx = _ItemCtx(
                item_kind="MENTION",
                subject_ref=mention_ref(mention.mention_id),
                decision_key=key,
                evidence_ids=list(mention.evidence_ids),
                rule_id="guard:mesh-snapshot-mismatch",
                alignment_run_id=alignment.alignment_run_id,
                features=features,
            )
            payload = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail=(
                    f"Alignment used MeSH snapshot {alignment.mesh_snapshot_id} but the KG uses "
                    f"{run.kg.mesh_snapshot_id}; re-align before deciding."
                ),
                candidate_mappings=_candidate_mappings(alignment),
            )
            return [
                self._emit(
                    run,
                    ctx.spec(
                        UpdateAction.VERIFY_MORE, payload, reason_codes=[ReasonCode.ALIGNMENT_MESH_SNAPSHOT_MISMATCH]
                    ),
                )
            ]

        decision = self.policy.mention_strategy(alignment)
        ctx = _ItemCtx(
            item_kind="MENTION",
            subject_ref=mention_ref(mention.mention_id),
            decision_key=key,
            evidence_ids=list(mention.evidence_ids),
            rule_id=decision.rule_id,
            alignment_run_id=alignment.alignment_run_id,
            reason_codes=decision.reason_codes,
            review_flags=decision.review_flags,
            features=features,
        )
        if decision.strategy is MentionStrategy.LINK_OR_ENRICH_LEXICAL:
            return self._decide_link(run, ctx, mention, alignment)
        if decision.strategy is MentionStrategy.CREATE_PROVISIONAL:
            return self._decide_provisional(run, ctx, mention, alignment)
        action = UpdateAction.HUMAN_REVIEW if decision.strategy is MentionStrategy.HUMAN_REVIEW else UpdateAction.VERIFY_MORE
        reason = (
            ReasonCode.POLICY_HUMAN_REVIEW if action is UpdateAction.HUMAN_REVIEW else ReasonCode.POLICY_VERIFY_MORE
        )
        payload = NonMutatingPayload(
            item_kind="MENTION",
            reason_detail=alignment.explanation or f"{alignment.mapping_type.value} mapping has no single reliable target.",
            candidate_mappings=_candidate_mappings(alignment),
        )
        return [self._emit(run, ctx.spec(action, payload, reason_codes=[reason]))]

    def _decide_link(
        self, run: _Run, ctx: _ItemCtx, mention: Mention, alignment: AlignmentResult
    ) -> list[UpdateProposal]:
        target = alignment.target_ref
        assert target is not None  # guaranteed by AlignmentResult for EXACT/SYNONYM
        if not run.kg.concept_exists(target):
            payload = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail=f"Selected target {target.id} is not present in KG snapshot r{run.kg.revision}.",
                candidate_mappings=_candidate_mappings(alignment),
            )
            return [
                self._emit(
                    run,
                    ctx.spec(UpdateAction.HUMAN_REVIEW, payload, reason_codes=[ReasonCode.TARGET_NOT_IN_KG_SNAPSHOT]),
                )
            ]
        proposals = self._lexical(run, ctx, mention, target, alignment.mapping_type)
        proposals.extend(self._merge_candidates(run, ctx, alignment, target))
        return proposals

    def _lexical(
        self, run: _Run, ctx: _ItemCtx, mention: Mention, target: Ref, mapping_type: MappingType,
        *, depends_on: tuple[str, ...] = (),
    ) -> list[UpdateProposal]:
        """Surface as a term of `target`. `depends_on`: `target` is introduced by a pending CREATE."""
        language = run.language
        surface_norm = normalize_surface(mention.surface)
        term_type = run.term_types.get(mention.mention_id, self.config.default_term_type)
        lookup = dd.lookup_lexical(run.kg, target, surface_norm, language)

        if lookup.official_term:
            payload = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail="Surface is already an official MeSH term of the target.",
                existing_entity_ref=target,
            )
            return [
                self._emit(
                    run,
                    ctx.spec(
                        UpdateAction.NO_OP,
                        payload,
                        target_ref=target,
                        reason_codes=[ReasonCode.ALREADY_OFFICIAL_MESH_TERM],
                        features={"kg_match": "OFFICIAL_TERM"},
                    ),
                )
            ]

        if lookup.denoting_term is not None:
            term = lookup.denoting_term
            return [
                self._existing_entity(
                    run,
                    ctx,
                    entity_ref=Ref(kind=RefKind.LEXICAL_TERM, id=term.term_id),
                    existing_evidence=term.evidence_ids,
                    risk_if_new_evidence=self.policy.base_risk(UpdateAction.ATTACH_EVIDENCE),
                )
            ]

        if lookup.other_terms:
            term = lookup.other_terms[0]
            payload = LinkPayload(
                term_id=term.term_id,
                surface=mention.surface,
                surface_norm=surface_norm,
                language=language,
                mapping_type=mapping_type,
                existing_denotations=list(term.denotes),
            )
            return [
                self._emit(
                    run,
                    ctx.spec(
                        UpdateAction.LINK,
                        payload,
                        target_ref=target,
                        reason_codes=[ReasonCode.LINK_EXISTING_TERM],
                        dedup_key=dd.link_dedup_key(term.term_id, target),
                        review_flags=[ReviewFlag.POLYSEMOUS_TERM] if term.denotes else [],
                        features={"kg_match": "TERM_EXISTS_FOR_OTHER_CONCEPT"},
                        depends_on=depends_on,
                    ),
                    check_pending=True,
                )
            ]

        payload = EnrichLexicalPayload(
            surface=mention.surface,
            surface_norm=surface_norm,
            language=language,
            term_type=term_type,
            mapping_type=mapping_type,
        )
        return [
            self._emit(
                run,
                ctx.spec(
                    UpdateAction.ENRICH_LEXICAL,
                    payload,
                    target_ref=target,
                    reason_codes=[ReasonCode.NEW_LEXICAL_TERM,
                                  *([ReasonCode.REFERENCES_PROPOSED_CONCEPT] if depends_on else [])],
                    dedup_key=dd.lexical_dedup_key(target, surface_norm, language, term_type),
                    features={"kg_match": "NONE"},
                    depends_on=depends_on,
                ),
                check_pending=True,
            )
        ]

    def _merge_candidates(
        self, run: _Run, ctx: _ItemCtx, alignment: AlignmentResult, target: Ref
    ) -> list[UpdateProposal]:
        """Two existing local concepts both judged EXACT/SYNONYM for one mention -> MERGE_LOCAL (always
        reviewed). Only within one language: local VI and ZH concepts are never merged
        (local-layer-design.md §4–5)."""
        if not self.config.enable_local_merge_detection or target.kind is not RefKind.LOCAL_CONCEPT:
            return []
        target_lc = run.kg.get_local_concept(target)
        out: list[UpdateProposal] = []
        for cand in sorted(alignment.candidates, key=lambda c: c.target_uri):
            other = cand.target_ref
            if (
                other.kind is not RefKind.LOCAL_CONCEPT
                or other == target
                or cand.semantic_relation not in (CandidateRelation.EXACT, CandidateRelation.SYNONYM)
                or not run.kg.concept_exists(other)
            ):
                continue
            other_lc = run.kg.get_local_concept(other)
            if target_lc is None or other_lc is None or not local_pair_allowed(target_lc.language, other_lc.language):
                continue
            payload = MergeLocalPayload(
                survivor_ref=target,
                merged_ref=other,
                basis_alignment_run_id=alignment.alignment_run_id,
                semantic_relation=cand.semantic_relation,
            )
            out.append(
                self._emit(
                    run,
                    ctx.spec(
                        UpdateAction.MERGE_LOCAL,
                        payload,
                        target_ref=target,
                        reason_codes=[ReasonCode.LOCAL_CONCEPT_DUPLICATE_CANDIDATE],
                        dedup_key=dd.merge_dedup_key(target, other),
                        review_flags=[ReviewFlag.MERGE_REQUIRES_REVIEW],
                        features={"merge_candidate": other.id},
                    ),
                    check_pending=True,
                )
            )
        return out

    def _typed_relation(
        self, run: _Run, ctx: _ItemCtx, lc_ref: Ref, alignment: AlignmentResult, depends_on: tuple[str, ...]
    ) -> list[UpdateProposal]:
        """Paper §2: a BROADER/NARROWER/RELATED match permits only a typed relation between the
        mention's own concept and the aligned target (two distinct concepts) — never identity."""
        target = alignment.target_ref
        if (
            alignment.mapping_type not in TYPED_RELATION_MAPPING_TYPES
            or target is None
            or target == lc_ref
            or not run.kg.concept_exists(target)
        ):
            return []
        target_lc = run.kg.get_local_concept(target)
        if not concept_pair_allowed(run.language, target, target_lc.language if target_lc else None):
            # A relation between local concepts stays within one language (VI–VI / ZH–ZH).
            return []
        relation = alignment.mapping_type.value
        if any(r.relation == relation and r.target_ref == target for r in run.kg.find_concept_relations(lc_ref)):
            payload = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail=f"{lc_ref.id} is already {relation} {target.id} in the KG.",
                existing_entity_ref=target,
            )
            return [self._emit(run, ctx.spec(UpdateAction.NO_OP, payload, target_ref=target,
                                             reason_codes=[ReasonCode.ALREADY_REPRESENTED]))]
        selected = next((c for c in alignment.candidates if c.target_uri == alignment.selected_target_uri), None)
        payload = LinkRelationPayload(
            source_ref=lc_ref,
            relation=relation,
            basis_alignment_run_id=alignment.alignment_run_id,
            retrieval_score=selected.retrieval_score if selected else None,
        )
        reasons = [ReasonCode.TYPED_RELATION_TO_ALIGNED_CONCEPT]
        if depends_on:
            reasons.append(ReasonCode.REFERENCES_PROPOSED_CONCEPT)
        return [
            self._emit(
                run,
                ctx.spec(
                    UpdateAction.LINK_RELATION,
                    payload,
                    target_ref=target,
                    reason_codes=reasons,
                    dedup_key=dd.relation_dedup_key(lc_ref, relation, target),
                    depends_on=depends_on,
                    features={"relation": relation},
                ),
                check_pending=True,
            )
        ]

    def _decide_provisional(
        self, run: _Run, ctx: _ItemCtx, mention: Mention, alignment: AlignmentResult
    ) -> list[UpdateProposal]:
        dedup_key, lc_ref = self._provisional_identity(run, mention)
        if run.kg.concept_exists(lc_ref):
            # Same label/lang/type was already created as a provisional concept: reuse it.
            proposals = self._lexical(run, ctx, mention, lc_ref, MappingType.EXACT)
            return proposals + self._typed_relation(run, ctx, lc_ref, alignment, ())

        label_norm = normalize_surface(mention.surface)
        payload = CreateProvisionalPayload(
            proposed_local_concept_id=lc_ref.id,
            preferred_label=mention.surface,
            label_norm=label_norm,
            language=run.language,
            entity_type=mention.entity_type,
            source_mapping_type=alignment.mapping_type,
            candidate_mappings=_candidate_mappings(alignment),
        )
        batch = run.batch.for_label(label_norm, run.language.value, mention.entity_type)
        lookalikes = [
            c for c in dd.lookup_local_concepts(run.kg, label_norm, run.language) if c.local_concept_id != lc_ref.id
        ]
        # Same label/lang/type already pending: identity is structural (one CREATE + NO_OP duplicates),
        # the agent has nothing to decide.
        if self.agent is not None and run.pending_duplicate(dedup_key) is None:
            try:
                return self._agent_concept(run, ctx, mention, alignment, dedup_key, lc_ref, payload, batch, lookalikes)
            except AgentFailed as exc:
                if self.agent.config.on_failure == "FAIL":
                    raise _MentionDeferred(f"AGENT_FAILED:{exc.code}") from exc
                ctx = replace(ctx, reason_codes=(*ctx.reason_codes, ReasonCode.AGENT_UNAVAILABLE),
                              features={**ctx.features, "agent_error": exc.code})
        if batch["equivalent_concepts"] or batch["other_entity_types"]:
            # Paper §2: NIL alone does not justify a new concept; another candidate of this batch
            # suggests an equivalent (same surface linked elsewhere, or same label with another type).
            review = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail="Another mention of this batch suggests an equivalent concept: "
                + ", ".join(f"{k}={v}" for k, v in batch.items() if v) + ".",
                candidate_change={"action": UpdateAction.CREATE_PROVISIONAL.value, "payload": payload.model_dump(mode="json")},
                candidate_mappings=payload.candidate_mappings,
                existing_entity_ref=concept_ref_from_key(batch["equivalent_concepts"][0])
                if batch["equivalent_concepts"]
                else None,
            )
            return [
                self._emit(
                    run,
                    ctx.spec(UpdateAction.HUMAN_REVIEW, review, reason_codes=[ReasonCode.POSSIBLE_EQUIVALENT_IN_BATCH],
                             features={"batch": batch}),
                )
            ]
        if lookalikes:
            review = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail="A local concept with the same label exists but alignment did not select it.",
                candidate_change={"action": UpdateAction.CREATE_PROVISIONAL.value, "payload": payload.model_dump(mode="json")},
                candidate_mappings=payload.candidate_mappings,
                existing_entity_ref=Ref(kind=RefKind.LOCAL_CONCEPT, id=lookalikes[0].local_concept_id),
            )
            return [
                self._emit(
                    run,
                    ctx.spec(
                        UpdateAction.HUMAN_REVIEW, review, reason_codes=[ReasonCode.POSSIBLE_DUPLICATE_LOCAL_CONCEPT]
                    ),
                )
            ]
        return self._create(run, ctx, payload, dedup_key, lc_ref, alignment)

    def _create(
        self, run: _Run, ctx: _ItemCtx, payload: CreateProvisionalPayload, dedup_key: str, lc_ref: Ref,
        alignment: AlignmentResult, *, reason_codes: tuple[str, ...] = (),
    ) -> list[UpdateProposal]:
        create = self._emit(
            run,
            ctx.spec(
                UpdateAction.CREATE_PROVISIONAL,
                payload,
                reason_codes=[ReasonCode.NO_RELIABLE_EXACT_MAPPING, *reason_codes],
                dedup_key=dedup_key,
            ),
            check_pending=True,
        )
        introduced_by = create.payload.get("duplicate_of_proposal_id") or create.proposal_id
        return [create, *self._typed_relation(run, ctx, lc_ref, alignment, (introduced_by,))]

    # ------------------------------------------------------------ agent

    def _agent_concept(
        self, run: _Run, ctx: _ItemCtx, mention: Mention, alignment: AlignmentResult, dedup_key: str,
        lc_ref: Ref, payload: CreateProvisionalPayload, batch: dict[str, list[str]], lookalikes: list[Any],
    ) -> list[UpdateProposal]:
        """Concept identity decided by the agent (CREATE / SAME_AS a local concept / REVIEW). Raises
        `AgentFailed` when it cannot decide; the caller then falls back to the rules or defers."""
        assert self.agent is not None
        signals: dict[str, Any] = {}
        if batch["equivalent_concepts"]:
            signals["same_surface_linked_elsewhere_in_batch_to"] = [k.split(":", 1)[1] for k in batch["equivalent_concepts"]]
        if batch["other_entity_types"]:
            signals["same_label_proposed_with_entity_types"] = batch["other_entity_types"]
        if lookalikes:
            signals["local_concepts_with_same_label"] = [c.local_concept_id for c in lookalikes]
        request = ConceptRequest(
            surface=mention.surface,
            entity_type=mention.entity_type,
            language=run.language.value,
            context=self._mention_context(run, mention),
            mapping_type=alignment.mapping_type.value,
            aligned_target=alignment.selected_target_uri if alignment.mapping_type in TYPED_RELATION_MAPPING_TYPES else None,
            alignment_note=alignment.explanation,
            rule_signals=signals,
            linked_surfaces=self._linked_surfaces(run, mention),
        )
        index = self.agent.index_for(run.kg, open_creates(run.ledger, run.result.new_proposals))
        decision = enforce_concept_invariants(self.agent.decide_concept(request, index, exclude={lc_ref.key()}), request)
        ctx = replace(
            ctx,
            reason_codes=(*ctx.reason_codes, *decision.reason_codes),
            features={
                **ctx.features,
                "batch": batch,
                "agent": decision.trace,
                "agent_decision": decision.decision,
                "agent_reason": decision.reason,
                **({"agent_uncertainties": list(decision.uncertainties)} if decision.uncertainties else {}),
            },
        )
        cand = decision.candidate
        if decision.decision == "CREATE":
            return self._create(run, ctx, payload, dedup_key, lc_ref, alignment, reason_codes=(ReasonCode.AGENT_NEW_CONCEPT,))
        if decision.decision == "NOT_A_CONCEPT":
            # Nothing to create: the mention is rejected; records that need it as an argument stay unresolved.
            rejected = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail="Enrichment agent: the surface names no concept. " + (decision.reason or ""),
                candidate_mappings=payload.candidate_mappings,
            )
            return [self._emit(run, ctx.spec(UpdateAction.REJECT, rejected, reason_codes=[ReasonCode.AGENT_NOT_A_CONCEPT]))]
        if decision.decision == "REVIEW":
            suspected = cand.ref if cand is not None else (
                concept_ref_from_key(batch["equivalent_concepts"][0]) if batch["equivalent_concepts"]
                else Ref(kind=RefKind.LOCAL_CONCEPT, id=lookalikes[0].local_concept_id) if lookalikes
                else None
            )
            review = NonMutatingPayload(
                item_kind="MENTION",
                reason_detail="Enrichment agent: " + (decision.reason or "concept identity is uncertain."),
                candidate_change={"action": UpdateAction.CREATE_PROVISIONAL.value, "payload": payload.model_dump(mode="json")},
                candidate_mappings=payload.candidate_mappings,
                existing_entity_ref=suspected,
            )
            return [self._emit(run, ctx.spec(UpdateAction.HUMAN_REVIEW, review,
                                             reason_codes=[ReasonCode.AGENT_REQUESTED_REVIEW]))]
        assert cand is not None  # SAME_AS always names a candidate (checked when parsing)
        depends = (cand.introduced_by,) if cand.introduced_by else ()
        ctx = replace(
            ctx,
            reason_codes=(*ctx.reason_codes, ReasonCode.AGENT_SAME_AS_LOCAL_CONCEPT),
            review_flags=(*ctx.review_flags, ReviewFlag.MODEL_ONLY_EQUIVALENCE),
            features={**ctx.features, "agent_concept": cand.ref.key(), "agent_concept_introduced_by": cand.introduced_by},
        )
        return [
            *self._lexical(run, ctx, mention, cand.ref, MappingType.SYNONYM, depends_on=depends),
            *self._typed_relation(run, ctx, cand.ref, alignment, depends),
        ]

    @staticmethod
    def _mention_context(run: _Run, mention: Mention) -> list[str]:
        """Source text shown to the agent: the mention's evidence quotes, then descriptions of it."""
        quotes = [run.spans[e].quote for e in mention.evidence_ids if e in run.spans]
        descriptions = [d.text for d in run.extraction.descriptions if d.subject_mention_id == mention.mention_id]
        return list(dict.fromkeys([*quotes, *descriptions]))

    @staticmethod
    def _linked_surfaces(run: _Run, mention: Mention) -> list[dict[str, str]]:
        surfaces = {m.mention_id: m.surface for m in run.extraction.mentions}
        out = []
        for link in run.extraction.mention_links:
            if link.from_mention_id == mention.mention_id and link.to_mention_id in surfaces:
                out.append({"surface": surfaces[link.to_mention_id], "link": link.link_type})
            elif link.to_mention_id == mention.mention_id and link.from_mention_id in surfaces:
                out.append({"surface": surfaces[link.from_mention_id], "link": f"{link.link_type}_INVERSE"})
        return out

    # ----------------------------------------------------- descriptions

    def _reject(self, run: _Run, ctx: _ItemCtx, reason: ReasonCode, detail: str) -> None:
        self._emit(
            run,
            ctx.spec(
                UpdateAction.REJECT,
                NonMutatingPayload(item_kind=ctx.item_kind, reason_detail=detail),
                reason_codes=[reason],
            ),
        )

    def _process_description(self, run: _Run, desc: DescriptionCandidate) -> None:
        subject = Ref(kind=RefKind.DESCRIPTION_CANDIDATE, id=desc.description_candidate_id)
        evidence_ids = description_evidence(desc)
        stances = link_stances(desc.evidence_links)
        base = dict(item_kind="DESCRIPTION", subject_ref=subject, evidence_ids=evidence_ids, stances=stances)

        if not has_direct_support(stances):
            key = self._decision_key(run, "DESCRIPTION", desc.description_candidate_id, evidence_ids, resolution="UNSUPPORTED")
            if run.replay(key) is None:
                ctx = _ItemCtx(**base, decision_key=key, rule_id="description:unsupported")
                self._reject(run, ctx, ReasonCode.UNSUPPORTED_EXTRACTION, "Description cites only context, no supporting span.")
            return

        resolution = run.resolutions.get(desc.subject_mention_id)
        if resolution is None:
            run.add_pending("DESCRIPTION", desc.description_candidate_id, "SUBJECT_MENTION_NOT_ALIGNED")
            return
        key = self._decision_key(
            run, "DESCRIPTION", desc.description_candidate_id, evidence_ids, resolution=resolution.signature()
        )
        if run.replay(key) is not None:
            return

        ctx = _ItemCtx(
            **base,
            decision_key=key,
            rule_id="description:baseline",
            supersedes=self._superseded(run, subject, key),
            features={"subject_resolved": resolution.concept_ref is not None},
        )
        description_type = desc.description_type
        language = Language(desc.language)
        content_hash = description_content_hash(desc.text)
        payload = EnrichDescriptionPayload(
            text=desc.text, content_hash=content_hash, language=language, description_type=description_type
        )

        if resolution.concept_ref is None:
            pending = NonMutatingPayload(
                item_kind="DESCRIPTION",
                reason_detail="Subject mention is not resolved to a concept in this snapshot.",
                candidate_change={"action": UpdateAction.ENRICH_DESCRIPTION.value, "payload": payload.model_dump(mode="json")},
            )
            self._emit(
                run,
                ctx.spec(
                    UpdateAction.VERIFY_MORE,
                    pending,
                    reason_codes=[ReasonCode.SUBJECT_UNRESOLVED],
                    depends_on=resolution.depends_on,
                ),
            )
            return

        target = resolution.concept_ref
        references = [ReasonCode.REFERENCES_PROPOSED_CONCEPT] if resolution.depends_on else []
        existing = dd.lookup_description(run.kg, target, language, description_type, content_hash)
        if existing is not None:
            self._existing_entity(
                run,
                ctx,
                entity_ref=Ref(kind=RefKind.DESCRIPTION, id=existing.description_id),
                existing_evidence=existing.evidence_ids,
                risk_if_new_evidence=self.policy.base_risk(UpdateAction.ATTACH_EVIDENCE),
            )
            return
        self._emit(
            run,
            ctx.spec(
                UpdateAction.ENRICH_DESCRIPTION,
                payload,
                target_ref=target,
                reason_codes=[ReasonCode.NEW_DESCRIPTION, *references],
                dedup_key=dd.description_dedup_key(target, description_type, content_hash, language),
                depends_on=resolution.depends_on,
            ),
            check_pending=True,
        )

    # ----------------------------------------------------------- claims

    def _process_claim(self, run: _Run, claim: ClaimCandidate) -> None:
        subject = Ref(kind=RefKind.CLAIM_CANDIDATE, id=claim.claim_candidate_id)
        evidence_ids = claim_evidence(claim)
        stances = claim_stances(claim)
        base = dict(item_kind="CLAIM", subject_ref=subject, evidence_ids=evidence_ids, stances=stances)

        def reject_once(resolution: str, rule_id: str, reason: ReasonCode, detail: str) -> None:
            key = self._decision_key(run, "CLAIM", claim.claim_candidate_id, evidence_ids, resolution=resolution)
            if run.replay(key) is None:
                self._reject(run, _ItemCtx(**base, decision_key=key, rule_id=rule_id), reason, detail)

        if not has_direct_support(stances):
            reject_once("UNSUPPORTED", "claim:unsupported", ReasonCode.UNSUPPORTED_EXTRACTION,
                        "Claim cites only context, no supporting span; not verified knowledge.")
            return
        if not self.policy.is_predicate_allowed(claim.predicate):
            reject_once("PREDICATE_NOT_ALLOWED", "claim:predicate-not-allowed", ReasonCode.PREDICATE_NOT_ALLOWED,
                        f"Predicate {claim.predicate!r} is not in the enrichment relation set.")
            return
        if not self.policy.is_storable_assertion(claim.modality, claim.statement_kind):
            reject_once("ASSERTION_NOT_STORABLE", "claim:assertion-not-storable", ReasonCode.ASSERTION_NOT_STORABLE,
                        f"Source states it as {claim.modality}/{claim.statement_kind}; "
                        "the policy does not store that as a claim.")
            return

        s_res = run.resolutions.get(claim.subject_mention_id)
        o_res = run.resolutions.get(claim.object_mention_id)
        if s_res is None or o_res is None:
            run.add_pending("CLAIM", claim.claim_candidate_id, "MENTION_NOT_ALIGNED")
            return
        key = self._decision_key(
            run,
            "CLAIM",
            claim.claim_candidate_id,
            evidence_ids,
            resolution={"subject": s_res.signature(), "object": o_res.signature()},
        )
        if run.replay(key) is not None:
            return

        polarity = Polarity(claim.polarity)
        author_refutes = claim.source_context.author_stance == "REFUTES"
        high_risk = self.policy.is_high_risk_predicate(claim.predicate) or self.policy.is_high_risk_statement_kind(
            claim.statement_kind
        )
        flags: list[str] = []
        reasons: list[str] = []
        if high_risk:
            flags.append(ReviewFlag.HIGH_RISK_CLAIM)
        if any(s is Stance.REFUTES for s in stances.values()) or author_refutes:
            flags.append(ReviewFlag.MIXED_EVIDENCE_STANCE)
        if author_refutes:
            reasons.append(ReasonCode.AUTHOR_REFUTES_CLAIM)
        ctx = _ItemCtx(
            **base,
            decision_key=key,
            rule_id="claim:baseline",
            reason_codes=tuple(reasons),
            review_flags=tuple(flags),
            supersedes=self._superseded(run, subject, key),
            features={
                "predicate": claim.predicate,
                "modality": claim.modality,
                "statement_kind": claim.statement_kind,
                "author_stance": claim.source_context.author_stance,
                "high_risk": high_risk,
                "subject_resolved": s_res.concept_ref is not None,
                "object_resolved": o_res.concept_ref is not None,
                "n_qualifiers": len(claim.qualifiers),
            },
        )
        claim_risk = RiskLevel.HIGH if (high_risk or author_refutes) else self.policy.base_risk(UpdateAction.ENRICH_CLAIM)
        qualifiers = [
            ClaimQualifier(type=q.type, value_text=q.value_text, applies_to=q.applies_to, evidence_ids=sorted(q.evidence_ids))
            for q in claim.qualifiers
        ]
        q_hash = qualifiers_hash(qualifiers)
        assertion = {
            "polarity": polarity,
            "modality": claim.modality,
            "statement_kind": claim.statement_kind,
            "author_stance": claim.source_context.author_stance,
            "attribution": claim.source_context.attribution,
        }

        if s_res.concept_ref is None or o_res.concept_ref is None:
            unresolved = []
            if s_res.concept_ref is None:
                unresolved.append(ReasonCode.SUBJECT_UNRESOLVED)
            if o_res.concept_ref is None:
                unresolved.append(ReasonCode.OBJECT_UNRESOLVED)
            pending = NonMutatingPayload(
                item_kind="CLAIM",
                reason_detail="Claim endpoints are not resolved to concepts in this snapshot.",
                candidate_change={
                    "action": UpdateAction.ENRICH_CLAIM.value,
                    "subject": s_res.concept_ref.key() if s_res.concept_ref else None,
                    "predicate": claim.predicate,
                    "object": o_res.concept_ref.key() if o_res.concept_ref else None,
                    **{k: str(v) for k, v in assertion.items()},
                    "qualifiers": [q.model_dump(mode="json") for q in qualifiers],
                },
            )
            self._emit(
                run,
                ctx.spec(
                    UpdateAction.VERIFY_MORE,
                    pending,
                    reason_codes=unresolved,
                    depends_on=[*s_res.depends_on, *o_res.depends_on],
                    risk_hint=claim_risk,
                ),
            )
            return

        s_ref, o_ref = s_res.concept_ref, o_res.concept_ref
        lookup = dd.lookup_claims(run.kg, s_ref, claim.predicate, o_ref, polarity, q_hash, claim.modality)
        if lookup.exact is not None:
            self._existing_entity(
                run,
                ctx,
                entity_ref=Ref(kind=RefKind.MEDICAL_CLAIM, id=lookup.exact.claim_id),
                existing_evidence=lookup.exact.evidence_ids,
                risk_if_new_evidence=claim_risk,
            )
            return

        conflict_flags = [ReviewFlag.POTENTIAL_CONFLICT] if lookup.conflicting else []
        payload = EnrichClaimPayload(
            subject_ref=s_ref,
            predicate=claim.predicate,
            object_ref=o_ref,
            **assertion,
            qualifiers=qualifiers,
            qualifiers_hash=q_hash,
            evidence_stances=stances,
            related_claim_ids=[c.claim_id for c in lookup.related],
            conflicting_claim_ids=[c.claim_id for c in lookup.conflicting],
            language=run.language,
        )
        self._emit(
            run,
            ctx.spec(
                UpdateAction.ENRICH_CLAIM,
                payload,
                target_ref=s_ref,
                reason_codes=[ReasonCode.NEW_CLAIM,
                              *([ReasonCode.REFERENCES_PROPOSED_CONCEPT] if s_res.depends_on or o_res.depends_on else [])],
                depends_on=[*s_res.depends_on, *o_res.depends_on],
                dedup_key=dd.claim_dedup_key(s_ref, claim.predicate, o_ref, polarity, claim.modality, q_hash),
                review_flags=conflict_flags,
                risk_hint=RiskLevel.HIGH if (lookup.conflicting or claim_risk is RiskLevel.HIGH) else claim_risk,
            ),
            check_pending=True,
        )
