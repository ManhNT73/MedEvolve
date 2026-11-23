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
VALIDATION_NAMESPACE = uuid.UUID("c41e8b27-9d3a-4f5c-b6e2-7a8d9c0b1e04")
ALIGNMENT_NAMESPACE = uuid.UUID("5d2b7e90-3c1f-4a6d-9e8b-1f2a3b4c5d05")
EVOLUTION_NAMESPACE = uuid.UUID("e2a94f6b-7c3d-4e1a-a5b8-9d0c1e2f3a06")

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


def validation_id_for(kind: str, *parts: str) -> str:
    """Deterministic IDs for validation runs, review tasks and audit entries (Module 5)."""
    return str(uuid.uuid5(VALIDATION_NAMESPACE, kind + ":" + stable_hash(list(parts))))


def alignment_run_id_from_key(alignment_key: str) -> str:
    """Alignment run IDs derive from the alignment key so a replay reuses the same ID (Module 3)."""
    return str(uuid.uuid5(ALIGNMENT_NAMESPACE, alignment_key))


def evolution_id_for(kind: str, *parts: str) -> str:
    """Deterministic IDs of Module 6: update events and the local records an apply creates.

    Derived from the proposal (or trigger event), never from time, so a retried apply MERGEs onto
    the same records (§13.2 step 3).
    """
    return str(uuid.uuid5(EVOLUTION_NAMESPACE, kind + ":" + stable_hash(list(parts))))


def event_id_for(event_type: str, aggregate_id: str) -> str:
    return str(uuid.uuid5(EVENT_NAMESPACE, f"{event_type}:{aggregate_id}"))
