"""Explicit, versioned profiles and registries; no network or model calls."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from medevolve.ingestion.models import Contract, digest
from .models import ControllerDraft, EntityType, ExtractionDraft, ExtractionResult, Language, Predicate, QualifierType, SupportCheck


class BackendProfile(Contract):
    model_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    temperature: float = Field(default=0, ge=0, le=2)
    max_output_tokens: int = Field(default=1600, ge=1)
    tool_choice: Literal["auto"] = "auto"
    input_price_per_million: float = Field(gt=0, allow_inf_nan=False)
    output_price_per_million: float = Field(gt=0, allow_inf_nan=False)
    request_timeout_seconds: float = Field(default=90, gt=0, le=120)
    max_transport_attempts: int = Field(default=3, ge=1, le=3)
    reasoning_enabled: Literal[False] = False


class RuntimeLimits(Contract):
    max_adaptive_decisions_per_unit: int = Field(default=8, ge=1)
    max_repairs_per_unit: int = Field(default=2, ge=0)
    max_context_reads_per_unit: int = Field(default=2, ge=0)
    no_progress_step_limit: int = Field(default=2, ge=1)
    max_model_calls_per_run: int = Field(default=200, ge=1)
    max_total_model_tokens_per_run: int = Field(default=500000, ge=1)
    run_deadline_seconds: int = Field(default=1800, ge=1)
    max_cost_usd_per_run: float = Field(default=1, gt=0, allow_inf_nan=False)
    pilot_cost_cap_usd: float = Field(default=1, gt=0, le=1, allow_inf_nan=False)
    pilot_id: str = Field(default="module2-small-pilot-v1", pattern=r"^[A-Za-z0-9._-]{1,64}$")
    target_source_context_tokens: int = Field(default=1800, ge=1)
    max_source_context_tokens: int = Field(default=3000, ge=1)

    @model_validator(mode="after")
    def budgets(self):
        if self.max_cost_usd_per_run > self.pilot_cost_cap_usd or self.target_source_context_tokens > self.max_source_context_tokens:
            raise ValueError("PROFILE_LIMITS_INVALID")
        return self


class ExtractionProfile(Contract):
    schema_version: Literal["1.0"] = "1.0"
    profile_id: str = Field(min_length=1)
    input_event_schema_version: Literal["1.1"] = "1.1"
    result_schema_version: Literal["2.0"] = "2.0"
    supported_languages: list[Language] = Field(default_factory=lambda: ["vi", "zh", "mixed"], min_length=1)
    description_mode: Literal["EXTRACTIVE"] = "EXTRACTIVE"
    publish_partial_results: Literal[False] = False
    allow_cross_document_context: Literal[False] = False
    allow_external_retrieval: Literal[False] = False
    backend: BackendProfile
    limits: RuntimeLimits = Field(default_factory=RuntimeLimits)
    entity_registry: str = "entity_registry.v1.yaml"
    relation_registry: str = "relation_registry.v1.yaml"
    qualifier_registry: str = "qualifier_registry.v1.yaml"


class EntityRegistry(Contract):
    version: str
    eligible_types: list[EntityType] = Field(min_length=1)
    review_only_types: list[EntityType]


class RelationDefinition(Contract):
    direction: Literal["DIRECTED", "SYMMETRIC"]
    type_pairs: list[tuple[EntityType, EntityType]] = Field(min_length=1)
    description: str = Field(min_length=1)
    positive_example: str = Field(min_length=1)
    negative_example: str = Field(min_length=1)
    qualifier_rule: str = Field(min_length=1)


class RelationRegistry(Contract):
    version: str
    relations: dict[Predicate, RelationDefinition]


class QualifierRegistry(Contract):
    version: str
    types: list[QualifierType] = Field(min_length=1)
    critical_types: list[QualifierType]


@dataclass(frozen=True)
class LoadedProfile:
    config: ExtractionProfile
    entities: EntityRegistry
    relations: RelationRegistry
    qualifiers: QualifierRegistry
    snapshot_override: dict | None = None

    @property
    def snapshot(self):
        if self.snapshot_override is not None:
            return self.snapshot_override
        return {"config": self.config.model_dump(), "registry_hash": self.registry_hash, "registries": {"entities": self.entities.model_dump(), "relations": self.relations.model_dump(), "qualifiers": self.qualifiers.model_dump()}, "assertion_rules": self.rules, "prompt_hashes": {name: digest(value) for name, value in self.prompts.items()}, "runtime_version": "extraction-agent-v3"}

    @property
    def prompts(self):
        root = Path(__file__).parent / "prompts"
        return {name: (root / name).read_text(encoding="utf-8") for name in ("direct.v1.txt", "local_support_check.v1.txt", "examples.v1.json", "mentions.v1.txt", "staged.v1.txt", "targeted_repair.v1.txt", "controller.v1.txt")}

    @property
    def rules(self):
        if self.snapshot_override is not None:
            return self.snapshot_override["assertion_rules"]
        root = Path(__file__).parent / "rules"
        return {lang: yaml.safe_load((root / f"assertion_rules.{lang}.v1.yaml").read_text(encoding="utf-8")) for lang in ("vi", "zh")}

    @property
    def registry_hash(self):
        return digest({"entities": self.entities.model_dump(), "relations": self.relations.model_dump(), "qualifiers": self.qualifiers.model_dump()})

    @property
    def profile_hash(self):
        return digest({"snapshot": self.snapshot, "draft_schema": ExtractionDraft.model_json_schema(), "result_schema": ExtractionResult.model_json_schema(), "check_schema": SupportCheck.model_json_schema(), "controller_schema": ControllerDraft.model_json_schema()})

    def permits_pair(self, predicate: str, subject_type: str, object_type: str):
        relation = self.relations.relations.get(predicate)
        if relation is None:
            return False
        pair = (subject_type, object_type)
        return pair in relation.type_pairs or (relation.direction == "SYMMETRIC" and pair[::-1] in relation.type_pairs)


def load_profile(path="configs/extraction/medical-vi-zh-v1.yaml") -> LoadedProfile:
    path = Path(path).resolve()
    config = ExtractionProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    def read(name, model):
        target = (path.parent / name).resolve()
        if not target.is_relative_to(path.parent):
            raise ValueError("REGISTRY_PATH_DENIED")
        return model.model_validate(yaml.safe_load(target.read_text(encoding="utf-8")))

    loaded = LoadedProfile(config, read(config.entity_registry, EntityRegistry), read(config.relation_registry, RelationRegistry), read(config.qualifier_registry, QualifierRegistry))
    eligible = set(loaded.entities.eligible_types)
    if "OTHER_MEDICAL" in eligible or eligible & set(loaded.entities.review_only_types):
        raise ValueError("ENTITY_REGISTRY_INVALID")
    for definition in loaded.relations.relations.values():
        if any(subject not in eligible or obj not in eligible for subject, obj in definition.type_pairs):
            raise ValueError("RELATION_TYPE_PAIR_INVALID")
    if not set(loaded.qualifiers.critical_types).issubset(loaded.qualifiers.types):
        raise ValueError("QUALIFIER_REGISTRY_INVALID")
    return loaded
