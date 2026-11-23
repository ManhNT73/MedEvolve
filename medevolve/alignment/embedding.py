"""Multilingual embedding retrieval (§6.2 step 4).

Pluggable: any OpenAI-compatible `/embeddings` endpoint (e.g. a local server hosting BGE-M3).
The spec lists BGE-M3 as a configuration to try, NOT a validated default; embedding retrieval is
off in `configs/alignment_policy.yaml` until a model is chosen (D8) and evaluated. A cosine score
only ranks candidates; it never decides equivalence (§6.2, §18.1).
"""

from __future__ import annotations

import math
import os
from typing import Any, Protocol

import httpx

from medevolve.alignment.config import EmbeddingConfig


class Embedder(Protocol):
    def identity(self) -> dict[str, Any]:
        """Stable description; part of the alignment key."""
        ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else vector


def cosine_unit(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


class OpenAICompatibleEmbedder:
    def __init__(self, config: EmbeddingConfig, *, client: httpx.Client | None = None):
        if not (config.model and config.base_url):
            raise ValueError("embedding model and base_url are required")
        self.config = config
        api_key = os.environ.get(config.api_key_env) if config.api_key_env else None
        if config.api_key_env and not api_key:
            raise RuntimeError(f"{config.api_key_env} is required for the embedding endpoint")
        headers = {"Authorization": "Bearer " + api_key} if api_key else {}
        self.client = client or httpx.Client(
            base_url=config.base_url, timeout=config.request_timeout_seconds, headers=headers, trust_env=False
        )
        self._cache: dict[str, list[float]] = {}

    def identity(self) -> dict[str, Any]:
        return {"kind": "openai-compatible", "model": self.config.model, "base_url": self.config.base_url}

    def embed(self, texts: list[str]) -> list[list[float]]:
        missing = [t for t in dict.fromkeys(texts) if t not in self._cache]
        for i in range(0, len(missing), self.config.batch_size):
            batch = missing[i : i + self.config.batch_size]
            response = self.client.post("/embeddings", json={"model": self.config.model, "input": batch})
            response.raise_for_status()
            data = sorted(response.json()["data"], key=lambda d: d["index"])
            if len(data) != len(batch):
                raise RuntimeError("embedding endpoint returned a different number of vectors")
            for text, item in zip(batch, data, strict=True):
                self._cache[text] = unit([float(x) for x in item["embedding"]])
        return [self._cache[t] for t in texts]
