"""Text normalization for dedup keys only.

Original surfaces/texts are always preserved in payloads; these normalized forms
are used for matching and hashing (§6.2 step 1, §7.4).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from medevolve.domain.hashing import sha256_hex, stable_hash

_WHITESPACE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """NFKC + collapse whitespace. Keeps case (descriptions are content, not labels).

    NFKC folds full-width forms common in `zh` text and composes `vi` diacritics,
    so the same visible string hashes the same regardless of encoding form.
    """
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", text)).strip()


def normalize_surface(surface: str) -> str:
    """Label/term matching form: normalize_text + casefold."""
    return normalize_text(surface).casefold()


def description_content_hash(text: str) -> str:
    return sha256_hex(normalize_text(text))


def normalize_qualifiers(qualifiers: Any) -> list[list[str]]:
    """Comparable form of a claim's conditions (§7.4): sorted [type, applies_to, value] triples.

    Accepts Module 2 2.0 qualifiers (objects/dicts with type, applies_to, value_text) or the
    legacy `{type: value}` mapping of KG fixtures (applies_to = CLAIM). Order and duplicates of
    identical triples do not matter; empty values are dropped.
    """
    items: list[tuple[str, str, str]] = []
    if isinstance(qualifiers, dict):
        items = [(str(k), "CLAIM", str(v)) for k, v in qualifiers.items() if v is not None]
    else:
        for q in qualifiers or []:
            q = q if isinstance(q, dict) else q.model_dump()
            items.append((str(q["type"]), str(q.get("applies_to") or "CLAIM"), str(q.get("value_text") or "")))
    out = {
        (normalize_surface(t), a.upper(), normalize_surface(v))
        for t, a, v in items
        if normalize_surface(v)
    }
    return [list(x) for x in sorted(out)]


def qualifiers_hash(qualifiers: Any) -> str:
    return stable_hash(normalize_qualifiers(qualifiers))
