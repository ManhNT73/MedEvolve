"""Validation policy configuration (§8.4, §15.3, §16.3 `validation:`).

Values are MVP starting points, NOT calibrated (§8.4: no arbitrary 0.8/0.9; thresholds
are config and must be calibrated on a dev set). Change anything -> bump `policy_version`:
it is part of every validation key.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from medevolve.domain.enums import (
    MUTATING_ACTIONS,
    JudgeVerdict,
    Language,
    ReviewFlag,
    RiskLevel,
    TemporalStatus,
    UpdateAction,
    ValidationDecision,
)
from medevolve.domain.hashing import stable_hash

# §15.3 example risk policy (not clinically approved). Module 4's risk_hint can only raise it.
DEFAULT_BASE_RISK: dict[UpdateAction, RiskLevel] = {
    UpdateAction.LINK: RiskLevel.LOW,
    UpdateAction.LINK_RELATION: RiskLevel.MEDIUM,
    UpdateAction.ENRICH_LEXICAL: RiskLevel.LOW,
    UpdateAction.ENRICH_DESCRIPTION: RiskLevel.MEDIUM,
    UpdateAction.ENRICH_CLAIM: RiskLevel.MEDIUM,
    UpdateAction.CREATE_PROVISIONAL: RiskLevel.MEDIUM,
    UpdateAction.MERGE_LOCAL: RiskLevel.HIGH,
    UpdateAction.ATTACH_EVIDENCE: RiskLevel.LOW,
    UpdateAction.VERIFY_MORE: RiskLevel.LOW,
    UpdateAction.HUMAN_REVIEW: RiskLevel.MEDIUM,
    UpdateAction.REJECT: RiskLevel.LOW,
    UpdateAction.NO_OP: RiskLevel.LOW,
}

DEFAULT_FLAG_RISK: dict[str, RiskLevel] = {
    ReviewFlag.HIGH_RISK_CLAIM: RiskLevel.HIGH,
    ReviewFlag.POTENTIAL_CONFLICT: RiskLevel.HIGH,
    ReviewFlag.MIXED_EVIDENCE_STANCE: RiskLevel.HIGH,
    ReviewFlag.MERGE_REQUIRES_REVIEW: RiskLevel.HIGH,
    ReviewFlag.POLYSEMOUS_TERM: RiskLevel.MEDIUM,
    ReviewFlag.UPSTREAM_REVIEW_REQUESTED: RiskLevel.MEDIUM,
}

# Actions/claims §8.4 says always need a human in the MVP. Config cannot remove them.
MANDATORY_REVIEW_ACTIONS: frozenset[UpdateAction] = frozenset({UpdateAction.MERGE_LOCAL})

RISK_ORDER: dict[RiskLevel, int] = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


class JudgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # `lexical`: deterministic baseline (verbatim support only, abstains otherwise; ablation).
    # `llm`: LLM-as-a-judge via an OpenAI-compatible endpoint (§8.5) — the Module 5 agent.
    kind: Literal["lexical", "llm"] = "lexical"
    model: str | None = None
    provider: str | None = None
    # Endpoint, as the Module 3/4 agents: OpenRouter unless `base_url` / the env var `base_url_env`
    # names another OpenAI-compatible one (e.g. the local 9router); the key comes from the env var
    # `api_key_env` (None = OPENROUTER_API_KEY) and never enters configs or logs.
    base_url: str | None = None
    base_url_env: str | None = None
    api_key_env: str | None = None
    temperature: float = Field(default=0, ge=0, le=2)
    max_output_tokens: int = Field(default=600, ge=50)
    prompt_version: str = "validation-judge-v1"
    request_timeout_seconds: float = Field(default=60, gt=0, le=180)
    # OpenAI-compatible routers: sent as `reasoning_effort` (9router -> Gemini thinking level; "low" = no
    # reasoning tokens on gemini-3.8-flash, "none" is refused). None = not sent, and not in the dump/hash.
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    # OpenAI-compatible endpoints that switch reasoning on/off with `enable_thinking` (Qwen Cloud / DashScope
    # compatible mode; probe 2026-11-28: false = no reasoning tokens on deepseek-v4.1-flash). None = not sent,
    # and not in the dump/hash.
    enable_thinking: bool | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_endpoint(self, handler: Any) -> dict[str, Any]:
        # A config without an explicit endpoint dumps (and hashes) exactly as before these fields
        # existed, so validation keys and experiment / review-file fingerprints do not change.
        data = handler(self)
        for key in _ENDPOINT_FIELDS:
            if data.get(key) is None:
                data.pop(key, None)
        return data

    @model_validator(mode="after")
    def _llm_needs_model(self) -> JudgeConfig:
        if self.kind == "llm" and not self.model:
            raise ValueError("judge.kind=llm requires judge.model")
        if self.base_url and self.base_url_env:
            raise ValueError("judge: set base_url or base_url_env, not both")
        return self

    def endpoint_identity(self) -> dict[str, str]:
        """Where the model is served (part of the judge identity / cache key when not OpenRouter)."""
        return {k: v for k in ("base_url", "base_url_env") if (v := getattr(self, k))}


_ENDPOINT_FIELDS = ("base_url", "base_url_env", "api_key_env", "reasoning_effort", "enable_thinking")


class ValidationPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_name: str = "layered-gates-baseline"
    policy_version: str = "validation-v3"
    # Version of the gate code; part of the key like policy_version (§10.5 validation_runs).
    evaluator_version: str = "validation-gates-v2"

    supported_languages: list[Language] = Field(default_factory=lambda: [Language.VI, Language.ZH])

    # §16.3 `enable_auto_accept_for_low_risk: false`. Off => every mutating proposal that passes
    # the gates goes to human review.
    enable_auto_accept: bool = False
    # §8.4: lexical alias / description with exact mapping may be auto-accepted after all gates.
    auto_accept_actions: list[UpdateAction] = Field(
        default_factory=lambda: [
            UpdateAction.LINK,
            UpdateAction.LINK_RELATION,
            UpdateAction.ENRICH_LEXICAL,
            UpdateAction.ENRICH_DESCRIPTION,
            UpdateAction.ATTACH_EVIDENCE,
        ]
    )
    # §15.3: descriptions are MEDIUM and still eligible (grounding check + sample review).
    auto_accept_max_risk: RiskLevel = RiskLevel.MEDIUM

    # Independent of Module 4's lists on purpose: the gate must not trust the proposer's config.
    allowed_predicates: list[str] = Field(
        default_factory=lambda: [
            "HAS_SYMPTOM",
            "PREVENTION",
            "TREATMENT_CONTEXT",
            "CONTRAINDICATION",
            "ADVERSE_EFFECT",
            "ASSOCIATION",
            "HAS_RISK_FACTOR",
        ]
    )
    # §8.4: diagnosis/treatment/drug/risk claims -> human review in MVP (decision D6).
    high_risk_predicates: list[str] = Field(
        default_factory=lambda: ["TREATMENT_CONTEXT", "CONTRAINDICATION", "ADVERSE_EFFECT", "HAS_RISK_FACTOR"]
    )
    # Module 2 2.0 statement kinds that always need a human, independent of Module 4's config.
    high_risk_statement_kinds: list[str] = Field(default_factory=lambda: ["RECOMMENDATION"])
    base_risk: dict[UpdateAction, RiskLevel] = Field(default_factory=lambda: dict(DEFAULT_BASE_RISK))
    flag_risk: dict[str, RiskLevel] = Field(default_factory=lambda: dict(DEFAULT_FLAG_RISK))
    # Module 4 hints that always need a human.
    review_flags: list[str] = Field(default_factory=lambda: [str(f) for f in ReviewFlag])

    # Source policy (§8.1 dimension 1). Tier names are placeholders until decision D2.
    auto_accept_trust_tiers: list[str] = Field(default_factory=list)
    rejected_trust_tiers: list[str] = Field(default_factory=lambda: ["BLOCKED"])
    # Licence strings with these markers block auto-accept (decision D10 not settled).
    unverified_license_markers: list[str] = Field(default_factory=lambda: ["UNVERIFIED"])

    # Temporal validity (§8.1 dimension 5). None = no constraint.
    temporal_dispositions: dict[TemporalStatus, ValidationDecision | None] = Field(
        default_factory=lambda: {
            TemporalStatus.CURRENT_UNCONFIRMED: None,
            TemporalStatus.SUPERSEDED: ValidationDecision.NEEDS_MORE_EVIDENCE,
            TemporalStatus.RETRACTED_BY_SOURCE: ValidationDecision.REJECTED,
            TemporalStatus.UNKNOWN: ValidationDecision.PENDING_REVIEW,
        }
    )

    # V4 semantic validation (§8.2, §8.5).
    semantic_check_actions: list[UpdateAction] = Field(
        default_factory=lambda: [UpdateAction.ENRICH_DESCRIPTION, UpdateAction.ENRICH_CLAIM]
    )
    judge_dispositions: dict[JudgeVerdict, ValidationDecision | None] = Field(
        default_factory=lambda: {
            JudgeVerdict.SUPPORTS: None,
            JudgeVerdict.REFUTES: ValidationDecision.REJECTED,
            JudgeVerdict.INSUFFICIENT: ValidationDecision.REJECTED,
            JudgeVerdict.ABSTAIN: ValidationDecision.PENDING_REVIEW,
            JudgeVerdict.ERROR: ValidationDecision.PENDING_REVIEW,
        }
    )
    # The judge says the evidence states a condition the claim dropped (§8.2 V4).
    missing_qualifiers_disposition: ValidationDecision = ValidationDecision.PENDING_REVIEW
    judge: JudgeConfig = Field(default_factory=JudgeConfig)

    # Independent corroboration (paper §2, §15.2): copied or near-duplicate documents do not count.
    # Two supporting documents are one source when they share a known source cluster, are versions
    # of the same document, or their normalized texts have character-shingle Jaccard >= threshold.
    # Placeholder values, to be calibrated on labelled copy/non-copy pairs.
    near_duplicate_shingle_size: int = Field(default=5, ge=2, le=20)
    near_duplicate_jaccard: float = Field(default=0.8, gt=0, le=1)

    # FULL: every gate of §8.2. STRUCTURAL_ONLY_ABLATION: the paper's "w/o validation" ablation —
    # only structural checks remain (schema, anchor validity/provenance traceability, ontology
    # constraints, graph integrity); source reliability, temporal validity, the semantic judge,
    # corroboration and every human-review requirement are dropped. Experiments only.
    gate_profile: Literal["FULL", "STRUCTURAL_ONLY_ABLATION"] = "FULL"

    # Random audit of auto-accepted proposals (§8.5). Placeholder rate, not calibrated.
    audit_sample_rate: float = Field(default=0.1, ge=0, le=1)
    audit_sample_seed: str = "validation-audit-v1"

    @model_validator(mode="after")
    def _invariants(self) -> ValidationPolicyConfig:
        if bad := set(self.auto_accept_actions) - MUTATING_ACTIONS:
            raise ValueError(f"auto_accept_actions must be KG-mutating actions, got {sorted(bad)}")
        if forced := set(self.auto_accept_actions) & MANDATORY_REVIEW_ACTIONS:
            raise ValueError(f"{sorted(forced)} always require human review in the MVP (§8.4)")
        if UpdateAction.CREATE_PROVISIONAL in self.auto_accept_actions:
            # Decision D5 default: provisional + review. Change only after D5 is agreed.
            raise ValueError("CREATE_PROVISIONAL requires review until decision D5 is settled")
        if UpdateAction.ENRICH_CLAIM in self.auto_accept_actions and not self.high_risk_predicates:
            raise ValueError("auto-accepting claims requires a non-empty high_risk_predicates list")
        if not_allowed := set(self.high_risk_predicates) - set(self.allowed_predicates):
            raise ValueError(f"high_risk_predicates not in allowed_predicates: {sorted(not_allowed)}")
        if missing := set(UpdateAction) - set(self.base_risk):
            raise ValueError(f"base_risk missing {sorted(missing)}")
        if missing_t := set(TemporalStatus) - set(self.temporal_dispositions):
            raise ValueError(f"temporal_dispositions missing {sorted(missing_t)}")
        if missing_j := set(JudgeVerdict) - set(self.judge_dispositions):
            raise ValueError(f"judge_dispositions missing {sorted(missing_j)}")
        for verdict in (JudgeVerdict.ABSTAIN, JudgeVerdict.ERROR, JudgeVerdict.REFUTES, JudgeVerdict.INSUFFICIENT):
            # An unusable or negative judgement must never count as support.
            if self.judge_dispositions[verdict] is None:
                raise ValueError(f"judge verdict {verdict} must have a blocking disposition")
        if self.temporal_dispositions[TemporalStatus.RETRACTED_BY_SOURCE] is None:
            raise ValueError("RETRACTED_BY_SOURCE evidence must block acceptance")
        return self

    def config_hash(self) -> str:
        return stable_hash(self.model_dump(mode="json"))

    def max_risk(self, *levels: RiskLevel) -> RiskLevel:
        return max(levels, key=RISK_ORDER.__getitem__)


def load_validation_config(path: str | Path) -> ValidationPolicyConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return ValidationPolicyConfig.model_validate(data.get("validation", data))
