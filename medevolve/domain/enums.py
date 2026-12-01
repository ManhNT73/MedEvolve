"""Enumerations shared by modules 4–6.

Names follow the spec: mapping types §6.3, update actions §7.2, proposal
states §8.3, risk levels §15.3.
"""

from __future__ import annotations

from enum import StrEnum


class Language(StrEnum):
    VI = "vi"
    ZH = "zh"
    EN = "en"
    # Module 2 marks a record "mixed" when its text mixes languages; Module 5 does not accept it
    # unless configured (supported_languages).
    MIXED = "mixed"


class MappingType(StrEnum):
    """Alignment outcome for a mention (§6.3)."""

    EXACT = "EXACT"
    SYNONYM = "SYNONYM"
    BROADER = "BROADER"
    NARROWER = "NARROWER"
    RELATED = "RELATED"
    COMPOSITE = "COMPOSITE"
    AMBIGUOUS = "AMBIGUOUS"
    NIL = "NIL"


# Only these mapping types may ever become a LexicalTerm -> Concept denotation.
# Everything else is a candidate relation and must not be turned into an exact link.
RESOLVABLE_MAPPING_TYPES: frozenset[MappingType] = frozenset({MappingType.EXACT, MappingType.SYNONYM})

# Paper §2 "Ontology-Aware Extraction and Alignment": broader, narrower or related matches permit
# only a typed relation between two *distinct* concepts (LINK_RELATION), never an identity link.
TYPED_RELATION_MAPPING_TYPES: frozenset[MappingType] = frozenset(
    {MappingType.BROADER, MappingType.NARROWER, MappingType.RELATED}
)


class CandidateRelation(StrEnum):
    """Per-candidate semantic verdict from the alignment adjudicator."""

    EXACT = "EXACT"
    SYNONYM = "SYNONYM"
    BROADER = "BROADER"
    NARROWER = "NARROWER"
    RELATED = "RELATED"
    UNRELATED = "UNRELATED"
    UNKNOWN = "UNKNOWN"


class AlignmentStatus(StrEnum):
    """How the alignment verdict was reached (§6.5 `alignment_status`) [ĐỀ XUẤT]."""

    # The configured adjudicator (rules or LLM agent) produced the verdict.
    ADJUDICATED = "ADJUDICATED"
    # The adjudicator could not decide between candidates; verdict is AMBIGUOUS and needs review.
    ABSTAINED = "ABSTAINED"
    # The configured adjudicator failed; the deterministic baseline verdict is used and review is required.
    DEGRADED = "DEGRADED"


class AdjudicationCertainty(StrEnum):
    """Ordinal certainty of the semantic adjudicator for one candidate. NOT a probability (§15.1)."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class Stance(StrEnum):
    """Stance of one evidence span towards one record (Module 2 `EvidenceLink.stance`)."""

    SUPPORTS = "SUPPORTS"
    REFUTES = "REFUTES"
    # Context (heading, table header, attribution) that neither supports nor refutes on its own.
    CONTEXT_ONLY = "CONTEXT_ONLY"
    INSUFFICIENT = "INSUFFICIENT"


class Polarity(StrEnum):
    """Module 2 polarity vocabulary. UNDETERMINED never reaches an export (READY records only)."""

    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    UNDETERMINED = "UNDETERMINED"


class RefKind(StrEnum):
    # Upstream extraction items
    MENTION = "MENTION"
    DESCRIPTION_CANDIDATE = "DESCRIPTION_CANDIDATE"
    CLAIM_CANDIDATE = "CLAIM_CANDIDATE"
    # Graph entities (§10.2)
    MESH_RECORD = "MESH_RECORD"
    LOCAL_CONCEPT = "LOCAL_CONCEPT"
    LEXICAL_TERM = "LEXICAL_TERM"
    DESCRIPTION = "DESCRIPTION"
    MEDICAL_CLAIM = "MEDICAL_CLAIM"
    # Ledger entities
    PROPOSAL = "PROPOSAL"


CONCEPT_REF_KINDS: frozenset[RefKind] = frozenset({RefKind.MESH_RECORD, RefKind.LOCAL_CONCEPT})


class UpdateAction(StrEnum):
    """Action space of the Enrichment module (§7.2).

    ATTACH_EVIDENCE is a code-level split [ĐỀ XUẤT]: §7.4 requires that a
    duplicate with new evidence only *adds evidence*; that is still a graph
    change, so it needs its own atomic, reversible proposal.

    The paper groups the mutating actions into four change types (`ChangeType`,
    `change_type_of`): LINK, ENRICH, CREATE, MERGE. The other four actions are not
    graph changes; they record why nothing is written (deferred / rejected / no-op).
    """

    LINK = "LINK"
    # Typed relation between two distinct concepts from a BROADER/NARROWER/RELATED alignment
    # (paper §2). Never an identity link; its source concept is usually a provisional one.
    LINK_RELATION = "LINK_RELATION"
    ENRICH_LEXICAL = "ENRICH_LEXICAL"
    ENRICH_DESCRIPTION = "ENRICH_DESCRIPTION"
    ENRICH_CLAIM = "ENRICH_CLAIM"
    CREATE_PROVISIONAL = "CREATE_PROVISIONAL"
    MERGE_LOCAL = "MERGE_LOCAL"
    ATTACH_EVIDENCE = "ATTACH_EVIDENCE"
    VERIFY_MORE = "VERIFY_MORE"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    REJECT = "REJECT"
    NO_OP = "NO_OP"


MUTATING_ACTIONS: frozenset[UpdateAction] = frozenset(
    {
        UpdateAction.LINK,
        UpdateAction.LINK_RELATION,
        UpdateAction.ENRICH_LEXICAL,
        UpdateAction.ENRICH_DESCRIPTION,
        UpdateAction.ENRICH_CLAIM,
        UpdateAction.CREATE_PROVISIONAL,
        UpdateAction.MERGE_LOCAL,
        UpdateAction.ATTACH_EVIDENCE,
    }
)


class ChangeType(StrEnum):
    """The four change types of the paper (§2 "Evidence-Guided Validation and KG Evolution").

    LINK   adds a supported mapping or relation (identity link, typed concept relation, medical claim);
    ENRICH adds a sourced description or attribute (multilingual term, description);
    CREATE introduces a provisional local concept;
    MERGE  consolidates duplicate local concepts, keeping provenance and redirects.
    """

    LINK = "LINK"
    ENRICH = "ENRICH"
    CREATE = "CREATE"
    MERGE = "MERGE"


_CHANGE_TYPE: dict[UpdateAction, ChangeType] = {
    UpdateAction.LINK: ChangeType.LINK,
    UpdateAction.LINK_RELATION: ChangeType.LINK,
    UpdateAction.ENRICH_CLAIM: ChangeType.LINK,
    UpdateAction.ENRICH_LEXICAL: ChangeType.ENRICH,
    UpdateAction.ENRICH_DESCRIPTION: ChangeType.ENRICH,
    UpdateAction.CREATE_PROVISIONAL: ChangeType.CREATE,
    UpdateAction.MERGE_LOCAL: ChangeType.MERGE,
}


def change_type_of(action: UpdateAction, entity_kind: RefKind | None = None) -> ChangeType | None:
    """Paper change type of a fine-grained action; None for the non-mutating outcomes.

    ATTACH_EVIDENCE adds a new anchor (provenance) to an existing statement, i.e. a new statement of
    the same type as the one it attaches to: a claim is a relation (LINK), a term or description an
    attribute (ENRICH).
    """
    if action is UpdateAction.ATTACH_EVIDENCE:
        return ChangeType.LINK if entity_kind is RefKind.MEDICAL_CLAIM else ChangeType.ENRICH
    return _CHANGE_TYPE.get(action)


class ProposalStatus(StrEnum):
    """Proposal state machine (§8.3)."""

    DRAFT = "DRAFT"
    READY_FOR_VALIDATION = "READY_FOR_VALIDATION"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    NEEDS_MORE_EVIDENCE = "NEEDS_MORE_EVIDENCE"
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED_BY_HUMAN = "APPROVED_BY_HUMAN"
    REJECTED_BY_HUMAN = "REJECTED_BY_HUMAN"
    APPLYING = "APPLYING"
    APPLIED = "APPLIED"
    APPLY_FAILED = "APPLY_FAILED"
    MANUAL_RECOVERY = "MANUAL_RECOVERY"


# A pending/applied proposal with the same dedup key blocks creating another
# identical change; a rejected one does not (new evidence may justify a retry).
DEDUP_BLOCKING_STATUSES: frozenset[ProposalStatus] = frozenset(ProposalStatus) - {
    ProposalStatus.REJECTED,
    ProposalStatus.REJECTED_BY_HUMAN,
}


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class MentionStrategy(StrEnum):
    """What the decision policy wants to do with an aligned mention."""

    LINK_OR_ENRICH_LEXICAL = "LINK_OR_ENRICH_LEXICAL"
    CREATE_PROVISIONAL = "CREATE_PROVISIONAL"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    VERIFY_MORE = "VERIFY_MORE"


class ReviewFlag(StrEnum):
    """Hints for Module 5 (Validation). Module 4 never decides acceptance."""

    UPSTREAM_REVIEW_REQUESTED = "UPSTREAM_REVIEW_REQUESTED"
    HIGH_RISK_CLAIM = "HIGH_RISK_CLAIM"
    POTENTIAL_CONFLICT = "POTENTIAL_CONFLICT"
    POLYSEMOUS_TERM = "POLYSEMOUS_TERM"
    MIXED_EVIDENCE_STANCE = "MIXED_EVIDENCE_STANCE"
    MERGE_REQUIRES_REVIEW = "MERGE_REQUIRES_REVIEW"
    # The mention is identified with an existing/pending local concept on the Module 4 agent's
    # judgement alone (no shared normalized label). Module 5 always sends it to a human.
    MODEL_ONLY_EQUIVALENCE = "MODEL_ONLY_EQUIVALENCE"


class ReasonCode(StrEnum):
    NEW_LEXICAL_TERM = "NEW_LEXICAL_TERM"
    LINK_EXISTING_TERM = "LINK_EXISTING_TERM"
    ALREADY_OFFICIAL_MESH_TERM = "ALREADY_OFFICIAL_MESH_TERM"
    ALREADY_REPRESENTED = "ALREADY_REPRESENTED"
    NEW_EVIDENCE_FOR_EXISTING = "NEW_EVIDENCE_FOR_EXISTING"
    DUPLICATE_OF_PENDING_PROPOSAL = "DUPLICATE_OF_PENDING_PROPOSAL"
    TARGET_NOT_IN_KG_SNAPSHOT = "TARGET_NOT_IN_KG_SNAPSHOT"
    NO_RELIABLE_EXACT_MAPPING = "NO_RELIABLE_EXACT_MAPPING"
    POLICY_HUMAN_REVIEW = "POLICY_HUMAN_REVIEW"
    POLICY_VERIFY_MORE = "POLICY_VERIFY_MORE"
    POSSIBLE_DUPLICATE_LOCAL_CONCEPT = "POSSIBLE_DUPLICATE_LOCAL_CONCEPT"
    LOCAL_CONCEPT_DUPLICATE_CANDIDATE = "LOCAL_CONCEPT_DUPLICATE_CANDIDATE"
    NEW_DESCRIPTION = "NEW_DESCRIPTION"
    NEW_CLAIM = "NEW_CLAIM"
    SUBJECT_UNRESOLVED = "SUBJECT_UNRESOLVED"
    OBJECT_UNRESOLVED = "OBJECT_UNRESOLVED"
    UNSUPPORTED_EXTRACTION = "UNSUPPORTED_EXTRACTION"
    PREDICATE_NOT_ALLOWED = "PREDICATE_NOT_ALLOWED"
    ALIGNMENT_MESH_SNAPSHOT_MISMATCH = "ALIGNMENT_MESH_SNAPSHOT_MISMATCH"
    # Module 2 2.0: the source states the relation as a question/hypothesis, not as reported knowledge.
    ASSERTION_NOT_STORABLE = "ASSERTION_NOT_STORABLE"
    # Module 2 2.0: the author reports the claim in order to refute it.
    AUTHOR_REFUTES_CLAIM = "AUTHOR_REFUTES_CLAIM"
    # Paper §2: a broader/narrower/related match becomes a typed relation between distinct concepts.
    TYPED_RELATION_TO_ALIGNED_CONCEPT = "TYPED_RELATION_TO_ALIGNED_CONCEPT"
    # Paper §2: before creating a concept, other candidates of the current batch are checked for
    # equivalents (same surface linked to an existing concept, or the same label proposed with
    # another entity type).
    POSSIBLE_EQUIVALENT_IN_BATCH = "POSSIBLE_EQUIVALENT_IN_BATCH"
    # The referenced concept is introduced by another proposal of the ledger (dependency order).
    REFERENCES_PROPOSED_CONCEPT = "REFERENCES_PROPOSED_CONCEPT"
    # Module 4 agent (concept identity before CREATE_PROVISIONAL).
    AGENT_NEW_CONCEPT = "AGENT_NEW_CONCEPT"
    AGENT_SAME_AS_LOCAL_CONCEPT = "AGENT_SAME_AS_LOCAL_CONCEPT"
    AGENT_REQUESTED_REVIEW = "AGENT_REQUESTED_REVIEW"
    # The surface names no concept (advice sentence, vague phrase, bare adjective): REJECT, no concept.
    AGENT_NOT_A_CONCEPT = "AGENT_NOT_A_CONCEPT"
    # The agent could not decide (provider error, invalid output, budget, replay cache miss): the
    # rule decision is used instead.
    AGENT_UNAVAILABLE = "AGENT_UNAVAILABLE"


# ------------------------------------------------------------------ Module 5


class ValidationDecision(StrEnum):
    """Outcome of one validation run (§8.3, §11.5). Ordered by severity in `DECISION_SEVERITY`."""

    ACCEPTED = "ACCEPTED"
    PENDING_REVIEW = "PENDING_REVIEW"
    NEEDS_MORE_EVIDENCE = "NEEDS_MORE_EVIDENCE"
    REJECTED = "REJECTED"


# The most severe disposition of any gate wins: a proposal that must be rejected is
# not sent to reviewers, and one that lacks evidence is not reviewed until it has it.
DECISION_SEVERITY: dict[ValidationDecision, int] = {
    ValidationDecision.ACCEPTED: 0,
    ValidationDecision.PENDING_REVIEW: 1,
    ValidationDecision.NEEDS_MORE_EVIDENCE: 2,
    ValidationDecision.REJECTED: 3,
}


class GateId(StrEnum):
    """Layered checks of §8.2."""

    V0_SCHEMA = "V0_SCHEMA"
    V1_EVIDENCE_SPAN = "V1_EVIDENCE_SPAN"
    V2_PROVENANCE = "V2_PROVENANCE"
    V3_ONTOLOGY = "V3_ONTOLOGY"
    V4_SEMANTIC = "V4_SEMANTIC"
    V5_RISK = "V5_RISK"
    V6_GRAPH_INTEGRITY = "V6_GRAPH_INTEGRITY"


class GateStatus(StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    SKIPPED = "SKIPPED"


class JudgeVerdict(StrEnum):
    """Support type of the evidence for the proposed content (§8.5) + ABSTAIN/ERROR."""

    SUPPORTS = "SUPPORTS"
    REFUTES = "REFUTES"
    INSUFFICIENT = "INSUFFICIENT"
    # The judge cannot decide (e.g. lexical baseline on a paraphrase): a human must.
    ABSTAIN = "ABSTAIN"
    # Model unavailable / output unusable. Never treated as support.
    ERROR = "ERROR"


class TemporalStatus(StrEnum):
    """Temporal validity of the evidence's document version (§8.1 dimension 5, §15.1)."""

    # The version is the source's current one; the source was not re-checked for this decision.
    CURRENT_UNCONFIRMED = "CURRENT_UNCONFIRMED"
    SUPERSEDED = "SUPERSEDED"
    RETRACTED_BY_SOURCE = "RETRACTED_BY_SOURCE"
    UNKNOWN = "UNKNOWN"


class CorroborationStatus(StrEnum):
    """Cross-source corroboration (§8.1 dimension 4, §15.2). Never assumed independent (D7)."""

    CORROBORATED = "CORROBORATED"
    SINGLE_SOURCE = "SINGLE_SOURCE"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"


class ActorRole(StrEnum):
    """Roles allowed to move proposals through the state machine (§12.4)."""

    AGENT_WORKER = "agent_worker"
    VALIDATOR_SERVICE = "validator_service"
    CLINICAL_REVIEWER = "clinical_reviewer"
    KG_WRITER = "kg_writer"
    # Manages MeSH snapshots separately from evidence updates (§9.4, §12.4).
    MESH_SYNC_SERVICE = "mesh_sync_service"
    ADMIN = "admin"


class ReviewTaskKind(StrEnum):
    # Blocks apply until a reviewer decides.
    PRE_APPLY = "PRE_APPLY"
    # Random audit of an auto-accepted proposal (§8.5); does not block apply.
    POST_ACCEPT_AUDIT = "POST_ACCEPT_AUDIT"


class ReviewTaskStatus(StrEnum):
    OPEN = "OPEN"
    DECIDED = "DECIDED"
    # A later validation run replaced the basis of this task.
    SUPERSEDED = "SUPERSEDED"


class ReviewDecision(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
