"""Coverage config. Bump `eval_version` on any change that can change a result: a model, a prompt, retrieval,
or the batching."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from kg_eval.core.endpoints import EvalConfig, JudgeEndpoint


class RetrievalConfig(BaseModel):
    """MINE-2 retrieval over G_0 / G_T."""

    model_config = ConfigDict(extra="forbid")

    embedding_model: str = Field(min_length=1)
    top_k: int = Field(default=10, ge=1)
    hop_k: int = Field(default=10, ge=0)
    hops: int = Field(default=2, ge=1, le=2)
    bm25_weight: float = Field(default=0.5, ge=0, le=1)
    bm25_k1: float = Field(default=1.5, gt=0)
    bm25_b: float = Field(default=0.75, ge=0, le=1)
    embed_batch_size: int = Field(default=256, ge=1)
    mesh_entry_terms: bool = True
    mesh_scr: bool = True


class Mine1Config(BaseModel):
    """MINE-1 on one article's own KG (its Module 2 output). KGGen code (`kg_gen.py` `retrieve` /
    `retrieve_context`): the k = 8 nodes most similar to the fact, then the edges of those nodes and of their
    direct neighbours."""

    model_config = ConfigDict(extra="forbid")

    top_k_nodes: int = Field(default=8, ge=1)
    depth: int = Field(default=2, ge=1, le=2)
    # The article's KG also holds Module 2's descriptions, as "<subject> HAS_<TYPE> <text>" triples (the
    # projection of G_0/G_T). False = claims only (the triples claim precision scores).
    include_descriptions: bool = False

    def identity(self) -> dict[str, Any]:
        """What contexts_m2.json records and checks; the claims-only default keeps the first runs' form."""
        return self.model_dump(exclude={"include_descriptions"} if not self.include_descriptions else None)


class CoverageEvalConfig(EvalConfig):
    languages: list[str] = Field(default_factory=lambda: ["vi"], min_length=1)
    facts_per_document: int = Field(default=15, ge=1)
    facts_prompt_version: str = "mine-facts-v1"
    judge_prompt_version: str = "mine-judge-v1"
    facts_per_call: int = Field(default=5, ge=1)
    generator: JudgeEndpoint
    retrieval: RetrievalConfig
    mine1: Mine1Config = Field(default_factory=Mine1Config)
