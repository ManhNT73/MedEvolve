"""Typed references to upstream items, graph entities and proposals."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from medevolve.domain.enums import RefKind
from medevolve.domain.hashing import LOCAL_CONCEPT_PREFIX

_MESH_HTTP = re.compile(r"^https?://id\.nlm\.nih\.gov/mesh/(?:\d{4}/)?(?P<id>[A-Za-z0-9_]+)$")


class Ref(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: RefKind
    id: str = Field(min_length=1)

    def key(self) -> str:
        return f"{self.kind.value}:{self.id}"


def concept_ref_from_uri(uri: str) -> Ref:
    """Map an alignment target URI to a concept reference.

    Accepted forms:
      - `mesh:<ID>` or `http(s)://id.nlm.nih.gov/mesh/[<year>/]<ID>` -> MESH_RECORD `mesh:<ID>`
      - `MEDE:LC:<UUID>` -> LOCAL_CONCEPT
    """
    value = uri.strip()
    if value.lower().startswith("mesh:") and len(value) > 5:
        return Ref(kind=RefKind.MESH_RECORD, id="mesh:" + value[5:])
    match = _MESH_HTTP.match(value)
    if match:
        return Ref(kind=RefKind.MESH_RECORD, id="mesh:" + match.group("id"))
    if value.upper().startswith(LOCAL_CONCEPT_PREFIX) and len(value) > len(LOCAL_CONCEPT_PREFIX):
        return Ref(kind=RefKind.LOCAL_CONCEPT, id=LOCAL_CONCEPT_PREFIX + value[len(LOCAL_CONCEPT_PREFIX) :])
    raise ValueError(f"Unrecognized concept URI: {uri!r} (expected mesh:<ID>, NLM MeSH URI or MEDE:LC:<UUID>)")


def mention_ref(mention_id: str) -> Ref:
    return Ref(kind=RefKind.MENTION, id=mention_id)
