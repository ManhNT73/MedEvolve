"""Text normalization for dedup keys only.

Original surfaces/texts are always preserved in payloads; these normalized forms
are used for matching and hashing (§6.2 step 1, §7.4).
"""

from __future__ import annotations

import re
import unicodedata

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


def normalize_qualifiers(qualifiers: dict[str, str]) -> dict[str, str]:
    """Drop empty qualifiers, normalize keys and values for comparison."""
    out: dict[str, str] = {}
    for key, value in qualifiers.items():
        if value is None:
            continue
        norm_value = normalize_surface(str(value))
        if norm_value:
            out[normalize_surface(key)] = norm_value
    return dict(sorted(out.items()))


def qualifiers_hash(qualifiers: dict[str, str]) -> str:
    return stable_hash(normalize_qualifiers(qualifiers))
