"""MedKGent's four-level scale, shared by claim precision and mapping precision."""

from __future__ import annotations

from collections import Counter
from typing import Iterable, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

RUBRIC = {3: "Correct", 2: "Likely Correct", 1: "Likely Incorrect", 0: "Incorrect"}
VALID_THRESHOLD = 2  # an item is valid when its score is at least 2


class Judgement(BaseModel):
    """One rater's score of one item (a triple or a link). ERROR = no usable answer: never counted as valid and
    reported apart from the scores."""

    model_config = ConfigDict(extra="forbid")

    # `triple_id` is the field name of the judgments.json files written before the refactor.
    item_id: str = Field(validation_alias=AliasChoices("item_id", "triple_id"))
    rater: str
    status: Literal["OK", "ERROR"]
    score: int | None = Field(default=None, ge=0, le=3)
    error: str | None = None
    rationale: str = ""
    cached: bool = False
    model_version: str | None = None

    @property
    def key(self) -> str:
        return self.item_id

    @property
    def valid(self) -> bool | None:
        return None if self.score is None else self.score >= VALID_THRESHOLD


def rubric() -> dict[str, str]:
    return {str(k): v for k, v in RUBRIC.items()}


def score_counts(scores: Iterable[int | None]) -> dict[str, int]:
    counts = Counter(scores)
    return {RUBRIC[s]: counts.get(s, 0) for s in (3, 2, 1, 0)}


def parse_human_score(value: str) -> int | None:
    """A cell of a human sheet: blank = not scored, else 0, 1, 2 or 3 ('2,0' and '2.0' accepted)."""
    value = value.strip().replace(",", ".")
    if not value:
        return None
    number = float(value)
    if number not in (0, 1, 2, 3):
        raise ValueError(f"score must be 0, 1, 2 or 3, got {value!r}")
    return int(number)
