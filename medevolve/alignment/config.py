"""Alignment policy configuration (§6, §16.3 `alignment:`).

All numbers are MVP starting points, NOT calibrated (§16.3: top_k=20 is a starting point;
thresholds must be calibrated on a dev set and frozen before test). Change anything ->
bump `policy_version`: it is part of every alignment key, so stored results are not
silently replayed under a different policy.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from medevolve.domain.enums import RESOLVABLE_MAPPING_TYPES, Language, MappingType
from medevolve.domain.hashing import stable_hash

RetrievalMethod = Literal["exact_alias", "lexical", "embedding"]

# Coarse MeSH tree-category guard per Module 2 entity type (registry v1). A type maps to the
# tree-number prefixes it may denote. Only *known* incompatibility blocks an equivalence; a
# candidate without tree numbers (local concept, unmapped SCR, fixture record) is "unknown".
DEFAULT_ENTITY_TYPE_TREE_PREFIXES: dict[str, list[str]] = {
    "DISEASE_OR_SYNDROME": ["C", "F03"],
    "SYMPTOM_OR_SIGN": ["C", "F01", "F03", "G"],
    "SIGN_OR_SYMPTOM": ["C", "F01", "F03", "G"],
    "DRUG_OR_CHEMICAL": ["D"],
    "INTERVENTION": ["E", "N"],
    "TEST_OR_MEASUREMENT": ["E", "G"],
    "ANATOMICAL_STRUCTURE": ["A"],
    "PATHOGEN": ["B"],
    "POPULATION": ["M", "N"],
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LexicalConfig(_Strict):
    ngram_sizes: list[int] = Field(default_factory=lambda: [2, 3], min_length=1)
    # Dice overlap of character n-grams below which a lexical hit is dropped (uncalibrated).
    min_similarity: float = Field(default=0.35, ge=0, le=1)
    # Also match Vietnamese surfaces with diacritics removed. Folded hits are only candidates:
    # diacritics distinguish words in Vietnamese, so they never count as exact evidence.
    accent_folding: bool = True


class EmbeddingConfig(_Strict):
    """Multilingual embedding retrieval (§6.2 step 4). Off until a model is chosen and evaluated (D8)."""

    enabled: bool = False
    model: str | None = None
    # OpenAI-compatible `/embeddings` endpoint (e.g. a local server hosting BGE-M3).
    base_url: str | None = None
    api_key_env: str | None = None
    # Cosine floor for a neighbour to become a candidate (uncalibrated).
    min_cosine: float = Field(default=0.5, ge=-1, le=1)
    batch_size: int = Field(default=64, ge=1)
    request_timeout_seconds: float = Field(default=60, gt=0, le=300)

    @model_validator(mode="after")
    def _needs_endpoint(self) -> EmbeddingConfig:
        if self.enabled and not (self.model and self.base_url):
            raise ValueError("embedding.enabled requires embedding.model and embedding.base_url")
        return self


class QueryTranslationConfig(_Strict):
    """Cross-lingual retrieval by query translation (decision-log 2026-11-29).

    Before adjudication, the alignment agent's model proposes English MeSH-style search terms for every
    mention whose language has no official MeSH terms (vi/zh), in batches; the terms are run through the
    same `CandidateIndex` (origin TRANSLATION, scoped to the mention's language). Hits are candidates only:
    a translated term is never identity evidence (`SURFACE_ORIGINS`), so an equivalence resting on it
    carries EQUIVALENCE_WITHOUT_TERM_MATCH. Needs `adjudication.kind: llm_agent` (same model and endpoint).
    """

    enabled: bool = False
    prompt_version: str = "query-translation-v1"
    # English terms per mention (preferred name first, then synonyms / the full form of an abbreviation).
    max_terms: int = Field(default=3, ge=1, le=5)
    # Distinct (surface, entity type) items per model call.
    batch_size: int = Field(default=25, ge=1, le=100)
    # Characters of source context shown per item (disambiguation only).
    max_context_chars: int = Field(default=160, ge=0, le=1000)


class RetrievalConfig(_Strict):
    methods: list[RetrievalMethod] = Field(default_factory=lambda: ["exact_alias", "lexical", "embedding"])
    # Per method, before fusion (§16.3 `top_k_candidates: 20`).
    top_k_candidates: int = Field(default=20, ge=1, le=200)
    # Candidates shown to the adjudicator after fusion. Exact-alias hits are always kept.
    max_candidates_for_adjudication: int = Field(default=10, ge=1, le=50)
    # Reciprocal rank fusion constant. Fusion orders candidates; it is not a probability.
    rrf_k: int = Field(default=60, ge=1)
    candidate_record_types: list[Literal["DESCRIPTOR", "SCR"]] = Field(default_factory=lambda: ["DESCRIPTOR", "SCR"])
    # Local concepts in these statuses are alignment targets (merged/deprecated ones are not).
    local_concept_statuses: list[str] = Field(default_factory=lambda: ["PROVISIONAL", "ACCEPTED"])
    lexical: LexicalConfig = Field(default_factory=LexicalConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    query_translation: QueryTranslationConfig = Field(default_factory=QueryTranslationConfig)

    @model_serializer(mode="wrap")
    def _omit_disabled_translation(self, handler: Any) -> dict[str, Any]:
        # Disabled = dumps (and hashes) exactly as before the field existed: stored alignments still replay.
        data = handler(self)
        if not self.query_translation.enabled:
            data.pop("query_translation", None)
        return data

    @model_validator(mode="after")
    def _consistent(self) -> RetrievalConfig:
        if "exact_alias" not in self.methods:
            raise ValueError("exact_alias retrieval is mandatory (§6.2 step 2: check Terms/entry terms first)")
        if self.max_candidates_for_adjudication > self.top_k_candidates:
            raise ValueError("max_candidates_for_adjudication must be <= top_k_candidates")
        return self


class AgentConfig(_Strict):
    """LLM alignment agent: bounded SEARCH/DECIDE loop over validated tools (§6.2 stage 2)."""

    model: str | None = None
    provider: str | None = None
    # OpenAI-compatible endpoint (None = OpenRouter) and the env var holding its key; e.g. a local
    # router at http://localhost:20128/v1. The key itself never goes into config or logs.
    base_url: str | None = None
    # Alternative to base_url: env var holding the URL (a private router address stays out of the
    # committed policy, the agent identity and the cache keys, which record the var's name instead).
    base_url_env: str | None = None
    api_key_env: str = "OPENROUTER_API_KEY"
    temperature: float = Field(default=0, ge=0, le=2)
    max_output_tokens: int = Field(default=900, ge=100)
    prompt_version: str = "alignment-agent-v2"
    request_timeout_seconds: float = Field(default=60, gt=0, le=180)
    # OpenAI-compatible routers: sent as `reasoning_effort` (9router -> Gemini thinking level; "low" = no
    # reasoning tokens on gemini-3.8-flash, "none" is refused). None = not sent, and not in the dump/hash.
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    # OpenAI-compatible endpoints that switch reasoning on/off with `enable_thinking` (Qwen Cloud / DashScope
    # compatible mode; probe 2026-11-28: false = no reasoning tokens on deepseek-v4.1-flash). None = not sent,
    # and not in the dump/hash.
    enable_thinking: bool | None = None
    # Model calls per mention, including SEARCH steps and one repair of an invalid answer.
    max_steps: int = Field(default=3, ge=1, le=6)
    max_queries_per_search: int = Field(default=3, ge=1, le=5)
    max_query_chars: int = Field(default=80, ge=10, le=200)
    # Characters of source context shown around the mention.
    max_context_chars: int = Field(default=600, ge=50, le=4000)
    max_scope_note_chars: int = Field(default=300, ge=0, le=2000)
    # Hard cap on model calls for one service instance (one batch). None = no cap.
    max_model_calls_per_batch: int | None = Field(default=200, ge=1)

    @model_serializer(mode="wrap")
    def _omit_unset_reasoning(self, handler: Any) -> dict[str, Any]:
        # Unset = dumps (and hashes) exactly as before the field existed.
        data = handler(self)
        for key in ("reasoning_effort", "enable_thinking"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class AdjudicationConfig(_Strict):
    # `rule`: deterministic ontology-aware baseline (B3). `llm_agent`: semantic adjudication (B4).
    kind: Literal["rule", "llm_agent"] = "rule"
    # Verdict when candidates exist but none has exact ontology evidence and no semantic
    # adjudicator ran: the rules cannot tell equivalence from relatedness, so they abstain.
    unverified_candidates_mapping: MappingType = MappingType.AMBIGUOUS
    # Request human review when EXACT/SYNONYM rests only on the model's judgement (no exact
    # Term/alias match). MVP default: true.
    review_model_only_equivalence: bool = True
    # Request review for NIL when the mention's language has no term coverage in the index and
    # no cross-lingual retrieval (embedding / agent search) ran: NIL is then mostly a language gap.
    review_nil_without_cross_lingual_retrieval: bool = True
    # What to do when the configured adjudicator fails (provider down, invalid output, budget):
    # FAIL = no result, retryable; DEGRADE = rule verdict + DEGRADED status + review.
    on_failure: Literal["FAIL", "DEGRADE"] = "FAIL"
    agent: AgentConfig = Field(default_factory=AgentConfig)

    @model_validator(mode="after")
    def _guards(self) -> AdjudicationConfig:
        if self.unverified_candidates_mapping in RESOLVABLE_MAPPING_TYPES:
            raise ValueError("unverified candidates can never become EXACT/SYNONYM (§6.2, §18.1)")
        if self.agent.base_url and self.agent.base_url_env:
            raise ValueError("adjudication.agent: set base_url or base_url_env, not both")
        if self.kind == "llm_agent" and not self.agent.model:
            raise ValueError("adjudication.kind=llm_agent requires adjudication.agent.model")
        return self


class AlignmentPolicyConfig(_Strict):
    policy_name: str = "hybrid-retrieval-ontology-rules"
    policy_version: str = "alignment-v2"
    supported_languages: list[Language] = Field(default_factory=lambda: [Language.VI, Language.ZH])
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    entity_type_tree_prefixes: dict[str, list[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_ENTITY_TYPE_TREE_PREFIXES.items()}
    )
    adjudication: AdjudicationConfig = Field(default_factory=AdjudicationConfig)

    @model_validator(mode="after")
    def _translation_needs_agent(self) -> AlignmentPolicyConfig:
        if self.retrieval.query_translation.enabled and self.adjudication.kind != "llm_agent":
            raise ValueError("retrieval.query_translation needs adjudication.kind=llm_agent (it uses the agent's model)")
        return self

    def config_hash(self) -> str:
        return stable_hash(self.model_dump(mode="json"))


def load_alignment_config(path: str | Path) -> AlignmentPolicyConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return AlignmentPolicyConfig.model_validate(data.get("alignment", data))
