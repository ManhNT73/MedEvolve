"""Hard invariants shared by modules 4–6.

`assert_no_official_mesh_mutation` is the guard named in spec §16.5; Module 4
runs it on every proposal it creates and Module 6 must run it again before apply.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from medevolve.domain.enums import RefKind, UpdateAction
from medevolve.domain.errors import OfficialMeshMutationError
from medevolve.domain.refs import Ref

# Payload keys that would mean "edit NLM content". Local layer data uses its own
# fields (e.g. Description.text), never these.
FORBIDDEN_OFFICIAL_FIELDS: frozenset[str] = frozenset(
    {
        "official_scope_note",
        "scope_note",
        "official_label",
        "official_preferred_term",
        "official_entry_terms",
        "tree_number",
        "tree_numbers",
        "mesh_record_patch",
    }
)


def _iter_keys(obj: Any) -> Iterator[str]:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            yield str(key)
            yield from _iter_keys(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_keys(item)


def _ref_kind(raw: Any) -> RefKind | None:
    if isinstance(raw, Ref):
        return raw.kind
    if isinstance(raw, Mapping) and "kind" in raw:
        return RefKind(raw["kind"])
    return None


def assert_no_official_mesh_mutation(action: UpdateAction, target_ref: Ref | None, payload: Mapping[str, Any]) -> None:
    forbidden = sorted(set(_iter_keys(payload)) & FORBIDDEN_OFFICIAL_FIELDS)
    if forbidden:
        raise OfficialMeshMutationError(f"{action}: payload touches official MeSH fields {forbidden}")

    if action is UpdateAction.MERGE_LOCAL:
        for field in ("survivor_ref", "merged_ref"):
            if _ref_kind(payload.get(field)) is not RefKind.LOCAL_CONCEPT:
                raise OfficialMeshMutationError("MERGE_LOCAL may only merge LocalConcepts, never MeSH records")

    if action is UpdateAction.ATTACH_EVIDENCE and _ref_kind(payload.get("entity_ref")) is RefKind.MESH_RECORD:
        raise OfficialMeshMutationError("Evidence attaches to local-layer entities, not to official MeSH records")

    if action is UpdateAction.CREATE_PROVISIONAL and target_ref is not None:
        raise OfficialMeshMutationError("CREATE_PROVISIONAL must not target an existing record")
