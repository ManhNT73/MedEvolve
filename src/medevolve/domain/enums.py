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


class CandidateRelation(StrEnum):
    """Per-candidate semantic verdict from the alignment adjudicator."""

    EXACT = "EXACT"
    SYNONYM = "SYNONYM"
    BROADER = "BROADER"
    NARROWER = "NARROWER"
    RELATED = "RELATED"
    UNRELATED = "UNRELATED"
    UNKNOWN = "UNKNOWN"


class Stance(StrEnum):
    SUPPORTS = "SUPPORTS"
    REFUTES = "REFUTES"
    INSUFFICIENT = "INSUFFICIENT"


class Polarity(StrEnum):
    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    UNCERTAIN = "UNCERTAIN"


class ClaimExtractionStatus(StrEnum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED_EXTRACTION = "UNSUPPORTED_EXTRACTION"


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
    """

    LINK = "LINK"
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
        UpdateAction.ENRICH_LEXICAL,
        UpdateAction.ENRICH_DESCRIPTION,
        UpdateAction.ENRICH_CLAIM,
        UpdateAction.CREATE_PROVISIONAL,
        UpdateAction.MERGE_LOCAL,
        UpdateAction.ATTACH_EVIDENCE,
    }
)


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
