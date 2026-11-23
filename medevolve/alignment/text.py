"""Matching forms for candidate retrieval (§6.2 step 1). Original surfaces are always kept."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from medevolve.domain.normalization import normalize_surface

_EDGE_PUNCT = "\"'“”‘’()[]{}<>«»「」『』（）【】,，.。;；:：!！?？、-–—·•*"
_WHITESPACE = re.compile(r"\s+")


def match_key(surface: str) -> str:
    """NFKC + casefold + whitespace collapse (shared `normalize_surface`) + strip edge punctuation."""
    return _WHITESPACE.sub(" ", normalize_surface(surface).strip(_EDGE_PUNCT + " ")).strip()


def fold_accents(text: str) -> str:
    """Remove combining marks (Vietnamese tones/diacritics) and map đ -> d. CJK is unchanged."""
    decomposed = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "D"))
    return unicodedata.normalize("NFC", "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn"))


def char_ngrams(text: str, sizes: list[int]) -> Counter[str]:
    """Character n-grams with boundary markers. Works for space-less Chinese and syllabic Vietnamese."""
    padded = f" {text} "
    grams: Counter[str] = Counter()
    for n in sizes:
        for i in range(max(0, len(padded) - n + 1)):
            gram = padded[i : i + n]
            if gram.strip():
                grams[gram] += 1
    return grams


def dice(a: Counter[str], b: Counter[str]) -> float:
    total = sum(a.values()) + sum(b.values())
    if not total:
        return 0.0
    return 2 * sum((a & b).values()) / total
