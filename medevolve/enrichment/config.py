"""Enrichment policy configuration (§16.3). Values are MVP starting points, not benchmarked."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from medevolve.domain.enums import RESOLVABLE_MAPPING_TYPES, MappingType, MentionStrategy, RiskLevel, UpdateAction
from medevolve.domain.hashing import stable_hash

DEFAULT_MAPPING_TYPE_ACTIONS: dict[MappingType, MentionStrategy] = {
    MappingType.EXACT: MentionStrategy.LINK_OR_ENRICH_LEXICAL,
    MappingType.SYNONYM: MentionStrategy.LINK_OR_ENRICH_LEXICAL,
    MappingType.BROADER: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.NARROWER: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.RELATED: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.NIL: MentionStrategy.CREATE_PROVISIONAL,
    MappingType.AMBIGUOUS: MentionStrategy.HUMAN_REVIEW,
    MappingType.COMPOSITE: MentionStrategy.HUMAN_REVIEW,
}

# §15.3 example risk policy (not clinically approved).
DEFAULT_BASE_RISK: dict[UpdateAction, RiskLevel] = {
    UpdateAction.LINK: RiskLevel.LOW,
    UpdateAction.LINK_RELATION: RiskLevel.MEDIUM,
    UpdateAction.ENRICH_LEXICAL: RiskLevel.LOW,
    UpdateAction.ENRICH_DESCRIPTION: RiskLevel.MEDIUM,
    UpdateAction.ENRICH_CLAIM: RiskLevel.MEDIUM,
    UpdateAction.CREATE_PROVISIONAL: RiskLevel.MEDIUM,
    UpdateAction.MERGE_LOCAL: RiskLevel.HIGH,
    UpdateAction.ATTACH_EVIDENCE: RiskLevel.LOW,
    UpdateAction.VERIFY_MORE: RiskLevel.MEDIUM,
    UpdateAction.HUMAN_REVIEW: RiskLevel.MEDIUM,
    UpdateAction.REJECT: RiskLevel.LOW,
    UpdateAction.NO_OP: RiskLevel.LOW,
}


class EnrichmentAgentConfig(BaseModel):
    """LLM enrichment agent (spec §7.3 "rule-based policy + LLM where semantics is needed"; ablation
    A7 = without it). It decides the concept identity of a mention the rules would turn into a new
    concept: CREATE / SAME_AS an existing or pending local concept / REVIEW (paper §2: before a new
    concept is proposed, local concepts and the other candidates are checked for equivalents)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(min_length=1)
    provider: str | None = None
    # OpenAI-compatible endpoint (None = OpenRouter) or the env var holding it; key from api_key_env.
    base_url: str | None = None
    base_url_env: str | None = None
    api_key_env: str = "OPENROUTER_API_KEY"
    temperature: float = Field(default=0, ge=0, le=2)
    max_output_tokens: int = Field(default=900, ge=100)
    prompt_version: str = "enrichment-agent-v3"
    request_timeout_seconds: float = Field(default=60, gt=0, le=180)
    # Model calls per mention, including SEARCH steps and one repair of an invalid answer.
    max_steps: int = Field(default=3, ge=1, le=6)
    max_queries_per_search: int = Field(default=3, ge=1, le=5)
    max_query_chars: int = Field(default=80, ge=10, le=200)
    # Source text shown around the mention (evidence quotes + descriptions of the same document).
    max_context_chars: int = Field(default=600, ge=50, le=4000)
    # Local-concept search (char n-gram Dice over accent-folded labels/terms; uncalibrated).
    max_candidates_shown: int = Field(default=8, ge=1, le=20)
    min_similarity: float = Field(default=0.35, ge=0, le=1)
    ngram_sizes: list[int] = Field(default_factory=lambda: [2, 3])
    # Hard cap on model calls for one service instance (one batch). None = no cap.
    max_model_calls_per_batch: int | None = Field(default=50, ge=1)
    # DEGRADE = use the rule decision (reason AGENT_UNAVAILABLE); FAIL = leave the mention pending.
    on_failure: Literal["DEGRADE", "FAIL"] = "DEGRADE"
    # OpenAI-compatible routers: sent as `reasoning_effort` (9router -> Gemini thinking level; "low" = no
    # reasoning tokens on gemini-3.8-flash, "none" is refused). None = not sent, and not in the dump/hash.
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    # OpenAI-compatible endpoints that switch reasoning on/off with `enable_thinking` (Qwen Cloud / DashScope
    # compatible mode; probe 2026-11-28: false = no reasoning tokens on deepseek-v4.1-flash). None = not sent,
    # and not in the dump/hash.
    enable_thinking: bool | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_reasoning(self, handler: Any) -> dict[str, Any]:
        # Unset = dumps (and hashes) exactly as before the field existed.
        data = handler(self)
        for key in ("reasoning_effort", "enable_thinking"):
            if data.get(key) is None:
                data.pop(key, None)
        return data

    @model_validator(mode="after")
    def _endpoint(self) -> EnrichmentAgentConfig:
        if self.base_url and self.base_url_env:
            raise ValueError("enrichment agent: set base_url or base_url_env, not both")
        return self


class EnrichmentPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_name: str = "rule-based-baseline"
    policy_version: str = "enrichment-policy-v4"
    mapping_type_actions: dict[MappingType, MentionStrategy] = Field(
        default_factory=lambda: dict(DEFAULT_MAPPING_TYPE_ACTIONS)
    )
    default_term_type: str = "SYNONYM"
    # §5.3 MVP relation set — NOT final; must be agreed with domain experts (decision D4).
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
    # §8.4: diagnosis/treatment/drug/risk claims require human review in MVP.
    high_risk_predicates: list[str] = Field(
        default_factory=lambda: ["TREATMENT_CONTEXT", "CONTRAINDICATION", "ADVERSE_EFFECT", "HAS_RISK_FACTOR"]
    )
    # Module 2 2.0 assertion: how the source states a relation. Only these become KG claims; a
    # question or hypothesis is not reported knowledge. Placeholder until decision D4.
    storable_modalities: list[str] = Field(default_factory=lambda: ["ASSERTED", "POSSIBLE"])
    storable_statement_kinds: list[str] = Field(
        default_factory=lambda: ["DESCRIPTIVE", "REPORTED_CLAIM", "RECOMMENDATION"]
    )
    # Source-reported recommendations are stored with provenance but always reviewed (§8.4, D6).
    high_risk_statement_kinds: list[str] = Field(default_factory=lambda: ["RECOMMENDATION"])
    honor_alignment_requires_review: bool = True
    enable_local_merge_detection: bool = True
    base_risk: dict[UpdateAction, RiskLevel] = Field(default_factory=lambda: dict(DEFAULT_BASE_RISK))
    # None = rule-based decisions only (the baseline; ablation A7).
    agent: EnrichmentAgentConfig | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_agent(self, handler: Any) -> dict[str, Any]:
        # A rule-only config dumps (and hashes) exactly as before the agent existed, so its proposal
        # IDs and the fingerprints of experiments / review files do not change.
        data = handler(self)
        if self.agent is None:
            data.pop("agent", None)
        return data

    @model_validator(mode="after")
    def _invariants(self) -> EnrichmentPolicyConfig:
        missing = set(MappingType) - set(self.mapping_type_actions)
        if missing:
            raise ValueError(f"mapping_type_actions missing {sorted(missing)}")
        for mapping_type, strategy in self.mapping_type_actions.items():
            # Invariant: a candidate/related/NIL match must never become an exact link (§9.2 rule 4).
            if strategy is MentionStrategy.LINK_OR_ENRICH_LEXICAL and mapping_type not in RESOLVABLE_MAPPING_TYPES:
                raise ValueError(f"{mapping_type} cannot map to {strategy}: only EXACT/SYNONYM may be linked")
            # An exact match must not spawn a duplicate local concept.
            if strategy is MentionStrategy.CREATE_PROVISIONAL and mapping_type in RESOLVABLE_MAPPING_TYPES:
                raise ValueError(f"{mapping_type} cannot map to CREATE_PROVISIONAL")
        if not_storable := set(self.high_risk_statement_kinds) - set(self.storable_statement_kinds):
            raise ValueError(f"high_risk_statement_kinds not storable: {sorted(not_storable)}")
        if not_allowed := set(self.high_risk_predicates) - set(self.allowed_predicates):
            raise ValueError(f"high_risk_predicates not in allowed_predicates: {sorted(not_allowed)}")
        if missing_risk := set(UpdateAction) - set(self.base_risk):
            raise ValueError(f"base_risk missing {sorted(missing_risk)}")
        return self

    def config_hash(self) -> str:
        return stable_hash(self.model_dump(mode="json"))


def load_policy_config(path: str | Path) -> EnrichmentPolicyConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return EnrichmentPolicyConfig.model_validate(data.get("enrichment", data))
