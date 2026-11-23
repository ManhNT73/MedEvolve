"""Events published by Module 4 (topic `proposal.created`, §12.1)."""

from __future__ import annotations

from typing import Literal

from medevolve.domain.enums import ProposalStatus, UpdateAction
from medevolve.domain.hashing import event_id_for
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.schemas import SCHEMA_VERSION, ContractModel

PROPOSAL_CREATED = "proposal.created"


class ProposalCreated(ContractModel):
    event_type: Literal["proposal.created"] = PROPOSAL_CREATED
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    # Deterministic: re-publishing the same proposal yields the same event_id,
    # so consumers can deduplicate under at-least-once delivery (§13.2).
    event_id: str
    proposal_id: str
    idempotency_key: str
    action: UpdateAction
    status: ProposalStatus
    kg_revision_at_decision: int
    mesh_snapshot_id: str

    @classmethod
    def from_proposal(cls, proposal: UpdateProposal) -> ProposalCreated:
        return cls(
            event_id=event_id_for(PROPOSAL_CREATED, proposal.proposal_id),
            proposal_id=proposal.proposal_id,
            idempotency_key=proposal.idempotency_key,
            action=proposal.action,
            status=proposal.status,
            kg_revision_at_decision=proposal.kg_revision_at_decision,
            mesh_snapshot_id=proposal.mesh_snapshot_id,
        )


# ------------------------------------------------------------------ Module 3

ALIGNMENT_COMPLETED = "alignment.completed"


class AlignmentCompleted(ContractModel):
    """Published by Module 3 once every eligible mention of an extraction run has an AlignmentResult.

    Consumer: Enrichment worker (§12.1). [ĐỀ XUẤT] payload; the event id is derived from the
    extraction run and the exact set of alignment runs, so re-publishing the same set is a duplicate
    under at-least-once delivery, while a re-alignment on a new KG revision is a new event.
    """

    event_type: Literal["alignment.completed"] = ALIGNMENT_COMPLETED
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    event_id: str
    extraction_run_id: str
    document_version_id: str
    # Schema of the extraction the mentions came from ("1.0" chunk-level or Module 2 "2.0").
    extraction_schema_version: str
    mesh_snapshot_id: str
    kg_revision: int
    alignment_run_ids: list[str]
    mention_count: int
    review_required_count: int
    nil_count: int
