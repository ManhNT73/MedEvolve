"""Module 5 — Validation Agent: layered quality gates V0–V6 + human review (§8).

It never writes to the KG. Entry points: `ValidationService` (gates, status, events)
and `ReviewService` (human decisions).
"""

from medevolve.validation.config import JudgeConfig, ValidationPolicyConfig, load_validation_config
from medevolve.validation.judge import (
    ChatClient,
    InMemoryJudgeCache,
    JudgeRequest,
    LexicalGroundingJudge,
    LLMSemanticJudge,
    OpenRouterChatClient,
    SemanticJudge,
    build_judge,
)
from medevolve.validation.review import ReviewService
from medevolve.validation.service import TemporalRevalidation, ValidationOutcome, ValidationService

__all__ = [
    "ChatClient",
    "InMemoryJudgeCache",
    "JudgeConfig",
    "JudgeRequest",
    "LLMSemanticJudge",
    "LexicalGroundingJudge",
    "OpenRouterChatClient",
    "ReviewService",
    "SemanticJudge",
    "TemporalRevalidation",
    "ValidationOutcome",
    "ValidationPolicyConfig",
    "ValidationService",
    "build_judge",
    "load_validation_config",
]
