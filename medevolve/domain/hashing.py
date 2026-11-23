"""Deterministic hashing / ID helpers used for idempotency (§11.4, §13.2)."""

from __future__ import annotations

import hashlib
import json
import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel

# Fixed namespaces: changing them changes every derived ID, so treat as frozen.
PROPOSAL_NAMESPACE = uuid.UUID("6f0d7c1e-6a43-4b0e-9a55-3c0f5b6e7a01")
LOCAL_CONCEPT_NAMESPACE = uuid.UUID("0b9f2d4c-1e7a-4c8b-8d3e-5a6f7b8c9d02")
EVENT_NAMESPACE = uuid.UUID("a7c3e5f1-2b4d-4e6f-8a9b-0c1d2e3f4a03")

LOCAL_CONCEPT_PREFIX = "MEDE:LC:"


def _default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"Not JSON-serializable for hashing: {type(obj)!r}")


def canonical_json(obj: Any) -> str:
    """Key-sorted, whitespace-free JSON. Same logical value -> same string."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_default)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stable_hash(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def proposal_id_from_key(idempotency_key: str) -> str:
    """Proposal IDs derive from the idempotency key so retries reuse the same ID."""
    return str(uuid.uuid5(PROPOSAL_NAMESPACE, idempotency_key))


def local_concept_id_from_key(dedup_key: str) -> str:
    """Deterministic `MEDE:LC:<UUID>` (§9.5) so dependents can reference it before apply."""
    return LOCAL_CONCEPT_PREFIX + str(uuid.uuid5(LOCAL_CONCEPT_NAMESPACE, dedup_key))


def event_id_for(event_type: str, aggregate_id: str) -> str:
    return str(uuid.uuid5(EVENT_NAMESPACE, f"{event_type}:{aggregate_id}"))
