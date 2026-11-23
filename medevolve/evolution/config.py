"""KG Evolution policy (§16.3 `evolution:` block). Bump `policy_version` on any change."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from medevolve.domain.hashing import stable_hash


class StaleRevisionPolicy(StrEnum):
    # Any commit after the validated revision -> 409 (simplest; every apply after the first revalidates).
    STRICT = "STRICT"
    # Apply on a newer revision only when no intermediate commit touched a key the validation read
    # (the "mechanism to prove safety" of §13.3); otherwise 409.
    REBASE_IF_DISJOINT = "REBASE_IF_DISJOINT"


class EvolutionPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_name: str = "deterministic-kg-writer"
    policy_version: str = "evolution-v1"
    writer_version: str = "kg-writer-v1"

    # §16.3 / §9.2 rule 1. The loader refuses `false`: there is no configuration in which a proposal
    # may edit NLM content.
    official_mesh_read_only: bool = True
    # §16.3: the apply request must carry the proposal's idempotency key (§12.3 `Idempotency-Key`).
    require_idempotency_key: bool = True
    # §16.3 / §13.3: optimistic concurrency. Refused when `false`.
    require_revision_check: bool = True
    stale_revision_policy: StaleRevisionPolicy = StaleRevisionPolicy.REBASE_IF_DISJOINT
    # Graph-write attempts before a proposal goes to MANUAL_RECOVERY (§8.3).
    max_apply_attempts: int = Field(default=3, ge=1)
    # Module 4 contract: gather the verified `additional_evidence_ids` of ACCEPTED NO_OP duplicates.
    gather_duplicate_evidence: bool = True

    @model_validator(mode="after")
    def _invariants(self) -> EvolutionPolicyConfig:
        if not self.official_mesh_read_only:
            raise ValueError("official_mesh_read_only must stay true (§9.2 rule 1)")
        if not self.require_revision_check:
            raise ValueError("require_revision_check must stay true (§13.3: never blind-apply)")
        return self

    def config_hash(self) -> str:
        return stable_hash(self.model_dump(mode="json"))


def load_evolution_config(path: str | Path) -> EvolutionPolicyConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return EvolutionPolicyConfig.model_validate(data.get("evolution", data))
