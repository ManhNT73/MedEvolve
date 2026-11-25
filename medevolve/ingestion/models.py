"""Versioned contracts shared by tools, controller and downstream consumers."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value: bytes | str | Any) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.sha256(value if isinstance(value, bytes) else canonical(value)).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True, validate_default=True)


class Limits(Contract):
    max_requests: int = Field(default=100, ge=1)
    max_rendered_pages: int = Field(default=5, ge=0)
    max_decisions: int = Field(default=20, ge=1)
    max_tokens: int = Field(default=40000, ge=1)
    max_repairs: int = Field(default=2, ge=0)
    no_progress_steps: int = Field(default=3, ge=1)
    deadline_seconds: int = Field(default=1800, ge=1)
    max_cost_usd: float = Field(default=0, ge=0)
    # Cap on document versions a run may create (None = no cap). Reaching it ends the run as
    # BUDGET_EXHAUSTED (DOCUMENT_QUOTA_REACHED); due URLs stay in the frontier for later runs.
    max_new_versions: int | None = Field(default=None, ge=1)


class SourcePolicy(Contract):
    allowed_hosts: list[str]
    allowed_paths: list[str] = Field(default_factory=list)
    discovery_urls: list[str] = Field(default_factory=list)
    resource_paths: dict[str, list[str]] = Field(default_factory=dict)
    approved: bool = False
    license_policy: str | None = None
    allow_store: bool = False
    allow_provider: bool = False
    enabled: bool = False
    auto_activate_repairs: bool = True
    respect_robots: bool = True
    min_delay_seconds: float = Field(default=2, ge=0)
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    max_response_bytes: int = Field(default=20000000, ge=1)
    max_attempts: int = Field(default=3, ge=1, le=5)
    max_redirects: int = Field(default=5, ge=0, le=10)
    discovery_interval_seconds: int = Field(default=21600, ge=1)
    revisit_interval_seconds: int = Field(default=604800, ge=1)
    archive_interval_seconds: int = Field(default=2592000, ge=1)
    unconditional_interval_seconds: int = Field(default=2592000, ge=1)
    removal_confirmations: int = Field(default=2, ge=2)
    removal_interval_seconds: int = Field(default=86400, ge=1)
    limits: Limits = Field(default_factory=Limits)


class Source(Contract):
    source_id: str
    name: str
    base_url: str
    language: Literal["vi", "zh", "mixed"]
    publisher_group: str | None = None
    content_types: list[str] = Field(default_factory=lambda: ["article"])
    trust_tier: str = "UNASSESSED"
    bootstrap_since: str | None = None
    bootstrap_until: str | None = None
    policy: SourcePolicy


class SourceAdapter(Contract):
    schema_version: Literal["1.0"] = "1.0"
    source_id: str
    template_id: str = "article"
    version: str = "v1"
    document_type: str = "article"
    discovery_methods: list[Literal["api", "rss", "sitemap", "html_listing"]] = ["html_listing"]
    seed_urls: list[str] = Field(default_factory=list)
    feed_urls: list[str] = Field(default_factory=list)
    sitemap_urls: list[str] = Field(default_factory=list)
    article_url_patterns: list[str] = Field(default_factory=list)
    listing_url_patterns: list[str] = Field(default_factory=list)
    excluded_path_patterns: list[str] = Field(default_factory=lambda: [r"/login", r"/search", r"/calendar"])
    drop_query_keys: list[str] = ["utm_source", "utm_medium", "utm_campaign", "fbclid"]
    listing_link_selector: str = "main a[href]"
    next_page_selector: str | None = 'a[rel="next"]'
    next_article_selector: str | None = None
    max_article_pages: int = Field(default=5, ge=1, le=20)
    title_selector: str = "h1"
    body_selector: str = "article"
    excluded_selectors: list[str] = ["nav", "footer", ".related", ".share", ".comments"]
    metadata_selectors: dict[str, str] = Field(default_factory=dict)
    block_role_selectors: dict[str, str] = Field(default_factory=dict)
    json_body_pointer: str = "/body"
    json_title_pointer: str = "/title"
    api_items_pointer: str = "/items"
    api_url_field: str = "url"
    api_next_pointer: str = "/next"
    xml_body_xpath: str = "//body"
    render_mode: Literal["none", "fallback", "required"] = "fallback"
    render_wait_selector: str | None = None
    max_listing_depth: int = Field(default=2, ge=0, le=10)
    max_pagination_pages: int = Field(default=20, ge=1, le=1000)
    max_sitemap_depth: int = Field(default=3, ge=0, le=8)
    allow_pdf: bool = True
    max_pdf_pages: int = Field(default=200, ge=1, le=2000)
    fallback_extractor: bool = True
    quality_profile_approved: bool = False
    min_body_chars: int = Field(default=80, ge=1)
    max_replacement_ratio: float = Field(default=0, ge=0, le=1)
    min_previous_content_ratio: float = Field(default=0.5, ge=0, le=1)
    max_link_density: float = Field(default=0.4, ge=0, le=1)
    required_headings: list[str] = Field(default_factory=list)
    source_timezone: str | None = None


class RawLocator(Contract):
    artifact_uri: str
    kind: Literal["xpath", "json_pointer", "pdf_bbox"]
    path: str
    page: int | None = None
    bbox: list[float] | None = None


class Block(Contract):
    block_id: str
    block_type: str
    section_path: list[str] = Field(default_factory=list)
    text: str
    start_char: int = 0
    end_char: int = 0
    raw_locator: RawLocator
    table: list[list[str]] | None = None


class QualityReport(Contract):
    gate_status: Literal["PASS", "REVIEW", "FAIL"]
    reasons: list[str] = Field(default_factory=list)
    measures: dict[str, Any] = Field(default_factory=dict)


class ParsedDocument(Contract):
    schema_version: Literal["1.0"] = "1.0"
    title: str | None = None
    language: str
    document_type: str = "article"
    metadata: dict[str, Any] = Field(default_factory=dict)
    blocks: list[Block]
    text: str
    outbound_references: list[str] = Field(default_factory=list)
    quality_report: QualityReport
    normalization_version: str = "nfc-blocks-v1"


class DocumentChunk(Contract):
    chunk_id: str
    document_version_id: str
    section_path: list[str]
    text: str
    language: str
    start_char: int
    end_char: int
    raw_locator: RawLocator
    parser_version: str
    text_hash: str
    block_ids: list[str]
    context_ranges: list[tuple[int, int]] = Field(default_factory=list)
    offset_unit: Literal["unicode_code_point"] = "unicode_code_point"


class AcquisitionPlan(Contract):
    schema_version: Literal["1.0"] = "1.0"
    plan_id: str
    agent_run_id: str
    plan_revision: int
    source_policy_hash: str
    objective: str
    discovery_channels: list[str]
    priority_groups: list[str] = Field(default_factory=list)
    batch_limits: dict[str, int] = Field(default_factory=dict)
    completion_checks: list[str] = Field(default_factory=list)
    checkpoint_ref: str | None = None


class InspectArgs(Contract):
    action: Literal["INSPECT_SOURCE"]
    url: str | None = None
    artifact_uri: str | None = None
    selector: str | None = None


class DiscoverArgs(Contract):
    action: Literal["DISCOVER_URLS"]
    channel: Literal["api", "rss", "sitemap", "html_listing"]
    endpoint: str


class BatchArgs(Contract):
    action: Literal["RUN_BATCH"]
    max_documents: int = Field(default=10, ge=1, le=100)


class RenderArgs(Contract):
    action: Literal["RENDER_SAMPLE"]
    fetch_id: str


class ProposeArgs(Contract):
    action: Literal["PROPOSE_ADAPTER"]
    base_version: str | None = None
    patch: dict[str, Any]


class TestArgs(Contract):
    action: Literal["TEST_ADAPTER"]
    candidate_id: str
    fixture_set_id: str


class ActivateArgs(Contract):
    action: Literal["ACTIVATE_ADAPTER"]
    candidate_id: str
    report_id: str
    expected_active_version: str | None = None


class PriorityArgs(Contract):
    action: Literal["REPRIORITIZE"]
    frontier_ids: list[str]


class ReviewArgs(Contract):
    action: Literal["REQUEST_REVIEW"]
    reason: str
    artifact_refs: list[str] = Field(default_factory=list)


class StopArgs(Contract):
    action: Literal["STOP_RUN"]
    status: Literal["COMPLETED_SCOPE", "REVIEW_REQUIRED", "FAILED"]


Action = Annotated[InspectArgs | DiscoverArgs | BatchArgs | RenderArgs | ProposeArgs | TestArgs | ActivateArgs | PriorityArgs | ReviewArgs | StopArgs, Field(discriminator="action")]


class AcquisitionDecision(Contract):
    schema_version: Literal["1.0"] = "1.0"
    agent_run_id: str
    decision_id: str
    plan_revision: int
    observation_ids: list[str]
    action: Action
    reason_code: str
    decision_summary: str
    expected_postcondition: str


class ToolObservation(Contract):
    schema_version: Literal["1.0"] = "1.0"
    observation_id: str
    action_id: str
    before_state_ref: str
    after_state_ref: str
    artifact_refs: list[str] = Field(default_factory=list)
    result_code: str
    measured_changes: dict[str, Any]
    budget_used: dict[str, Any]


class AcquisitionManifest(Contract):
    schema_version: Literal["1.0"] = "1.0"
    document_version_id: str
    source_id: str
    source_config_hash: str
    adapter_hash: str
    parser_version: str
    raw_hash: str
    text_hash: str
    content_hash: str
    raw_object_uri: str
    parsed_blocks_uri: str
    normalized_text_uri: str
    component_artifacts: list[str]
    quality_report: QualityReport
    agent_run_id: str
    plan_revision: int
    action_ids: list[str]
    agent_trace_uri: str
    environment: dict[str, str]


class DocumentVersionCreated(Contract):
    event_type: Literal["document.version.created"] = "document.version.created"
    schema_version: Literal["1.1"] = "1.1"
    event_id: str
    source_id: str
    document_id: str
    document_version_id: str
    language: str
    canonical_url: str
    content_hash: str
    parser_version: str
    raw_object_uri: str
    normalized_text_uri: str
    parsed_blocks_uri: str
    acquisition_manifest_uri: str
    published_at: str | None = None
    updated_at_source: str | None = None
    fetched_at: str


class DocumentRevisionEvent(Contract):
    schema_version: Literal["1.0"] = "1.0"
    event_type: Literal["document.version.superseded", "document.current_version.changed"]
    event_id: str
    source_id: str
    document_id: str
    previous_document_version_id: str
    document_version_id: str
    change_reason: Literal["SOURCE_CHANGE", "PARSER_REPROCESS", "SOURCE_REVERT"]
    observation_id: str | None = None
    observed_at: str | None = None


class DocumentSourceRemoved(Contract):
    schema_version: Literal["1.0"] = "1.0"
    event_type: Literal["document.source_removed"] = "document.source_removed"
    event_id: str
    source_id: str
    document_id: str
    document_version_id: str | None
    observation_ids: list[str]
    observed_at: str
    change_reason: Literal["SOURCE_REMOVED"] = "SOURCE_REMOVED"


class LLMConfig(Contract):
    model: str
    provider: str
    max_cost_usd: float = Field(gt=0)
    input_price_per_million: float = Field(ge=0)
    output_price_per_million: float = Field(ge=0)
    max_output_tokens: int = Field(default=2000, ge=1)
    temperature: float = Field(default=0, ge=0, le=2)
    prompt_version: str = "monitoring-acquisition-v3"
    tool_choice_mode: Literal["auto", "required", "function"] = "function"
    send_parallel_tool_calls: bool = True
    reasoning_enabled: bool | None = None
    max_response_repairs: int = Field(default=2, ge=0, le=3)
    request_timeout_seconds: float = Field(default=60, gt=0, le=180)
    # OpenAI-compatible endpoint other than OpenRouter (e.g. a 9router). None = OpenRouter.
    # The URL may be kept out of the repo through base_url_env; the key is read from api_key_env.
    base_url: str | None = None
    base_url_env: str | None = None
    api_key_env: str | None = None
    # OpenAI-compatible endpoint only: sent as `reasoning_effort` (9router -> Gemini thinking level; "low"
    # = no reasoning tokens on gemini-3.8-flash, "none" is refused upstream).
    reasoning_effort: Literal["low", "medium", "high"] | None = None

    @model_validator(mode="after")
    def pricing_is_explicit(self):
        if "REPLACE_" in self.model or "REPLACE_" in self.provider:
            raise ValueError("Replace model/provider placeholders before running")
        if self.base_url and self.base_url_env:
            raise ValueError("Set base_url or base_url_env, not both")
        if self.reasoning_effort is not None and not (self.base_url or self.base_url_env):
            raise ValueError("reasoning_effort needs an OpenAI-compatible endpoint (base_url / base_url_env)")
        if self.input_price_per_million == 0 and self.output_price_per_million == 0 and not self.model.endswith(":free"):
            raise ValueError("Specify conservative token prices for paid models")
        return self


class ControllerDraft(Contract):
    action: Action
    reason_code: str
    decision_summary: str
    expected_postcondition: str
    objective: str
    discovery_channels: list[str]
    priority_groups: list[str] = Field(default_factory=list)
    completion_checks: list[str]
    initial_actions: list[Action] = Field(default_factory=list)


class Experiment(Contract):
    schema_version: Literal["1.0"] = "1.0"
    state_db: str = "data/state.sqlite"
    artifact_root: str = "data/artifacts"
    registry: str = "configs/source_registry.yaml"
    adapter_dir: str = "configs/source_adapters"
    gold_dir: str = "data/gold"
    report_dir: str = "data/reports"
    llm: LLMConfig | None = None
    limits: Limits = Field(default_factory=Limits)
