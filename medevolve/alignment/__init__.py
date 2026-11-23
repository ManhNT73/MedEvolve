"""Module 3 — Alignment Agent: ontology-aware cross-lingual linking of mentions to MeSH (§6)."""

from medevolve.alignment.adjudication import (
    Adjudication,
    AdjudicationFailed,
    Adjudicator,
    RuleAdjudicator,
    enforce_invariants,
)
from medevolve.alignment.agent import CallBudget, LLMAlignmentAgent
from medevolve.alignment.config import AlignmentPolicyConfig, load_alignment_config
from medevolve.alignment.embedding import Embedder, OpenAICompatibleEmbedder
from medevolve.alignment.inputs import (
    AlignmentRequest,
    requests_from_chunk_extraction,
    requests_from_document_extraction,
)
from medevolve.alignment.records import AgentStep, AlignmentRunRecord
from medevolve.alignment.retrieval import Candidate, CandidateIndex, Query
from medevolve.alignment.service import (
    AlignmentBatchResult,
    AlignmentFailure,
    AlignmentService,
    build_adjudicator,
)

__all__ = [
    "Adjudication",
    "AdjudicationFailed",
    "Adjudicator",
    "AgentStep",
    "AlignmentBatchResult",
    "AlignmentFailure",
    "AlignmentPolicyConfig",
    "AlignmentRequest",
    "AlignmentRunRecord",
    "AlignmentService",
    "CallBudget",
    "Candidate",
    "CandidateIndex",
    "Embedder",
    "LLMAlignmentAgent",
    "OpenAICompatibleEmbedder",
    "Query",
    "RuleAdjudicator",
    "build_adjudicator",
    "enforce_invariants",
    "load_alignment_config",
    "requests_from_chunk_extraction",
    "requests_from_document_extraction",
]
