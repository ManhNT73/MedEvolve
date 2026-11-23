"""Durable records of an alignment run (`alignment_runs`, `mapping_candidates`, §10.5).

`AlignmentResult` is the published contract; `AlignmentRunRecord` additionally keeps the request
fingerprint, the retrieval trace and every adjudicator step (action, model, prompt hash, input
hash, raw and parsed output). No hidden model reasoning is stored (§6.5).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from medevolve.alignment.inputs import AlignmentRequest
from medevolve.domain.schemas import AlignmentResult


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentStep(_Frozen):
    step_no: int = Field(ge=1)
    action: str  # SEARCH / DECIDE / INVALID
    model_id: str | None = None
    model_version: str | None = None
    temperature: float | None = None
    prompt_version: str | None = None
    prompt_hash: str | None = None
    input_hash: str | None = None
    raw_output: str | None = None
    parsed: dict[str, Any] | None = None
    error_code: str | None = None
    cached: bool = False
    usage: dict[str, int] = Field(default_factory=dict)
    # SEARCH only: queries the executor ran and the candidate ids it added.
    queries: list[str] = Field(default_factory=list)
    new_candidate_uris: list[str] = Field(default_factory=list)


class RetrievalLog(_Frozen):
    queries: list[dict[str, Any]]
    hits_per_method: dict[str, int]
    candidate_uris: list[str]


class AlignmentRunRecord(_Frozen):
    alignment_key: str
    request: AlignmentRequest
    result: AlignmentResult
    index_identity: dict[str, Any]
    adjudicator_identity: dict[str, Any]
    policy_version: str
    retrieval: RetrievalLog
    steps: list[AgentStep] = Field(default_factory=list)
