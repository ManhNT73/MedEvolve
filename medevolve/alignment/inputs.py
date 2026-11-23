"""What Module 3 aligns: one mention in its source context (§6.1).

Two upstream shapes are accepted and reduced to `AlignmentRequest`:

* Module 2 `ExtractionResult` 2.0 (document-level, the real producer). Context comes from the
  normalized document text when given, else from the mention's evidence quotes.
* Shared `ExtractionResult` 1.0 (chunk-level, the contract Module 4 consumes and its fixtures).
  Context comes from the chunk text when given.

Source text is carried as data. Nothing here interprets it as instructions (§5.5).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from medevolve.domain.errors import ContractViolation
from medevolve.domain.hashing import stable_hash

if TYPE_CHECKING:
    from medevolve.domain.schemas import ExtractionResult as ChunkExtraction
    from medevolve.extraction.models import ExtractionResult as DocumentExtraction

ContextSource = Literal["DOCUMENT_TEXT", "CHUNK_TEXT", "EVIDENCE_QUOTE", "NONE"]

_HINT_TEXT_CHARS = 200


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SurfaceExpansion(_Frozen):
    """Another surface of the same mention, from a Module 2 mention link (abbreviation/coreference)."""

    surface: str = Field(min_length=1)
    link_type: Literal["ABBREVIATION_OF", "COREFERS_TO"]
    mention_id: str


class RecordHint(_Frozen):
    """Extracted records that mention this surface. Context for the adjudicator, not evidence of identity."""

    kind: Literal["CLAIM", "DESCRIPTION"]
    role: Literal["SUBJECT", "OBJECT"]
    predicate: str | None = None
    other_surface: str | None = None
    text: str | None = None


class AlignmentRequest(_Frozen):
    extraction_run_id: str = Field(min_length=1)
    extraction_schema_version: Literal["1.0", "2.0"]
    document_version_id: str = Field(min_length=1)
    mention_id: str = Field(min_length=1)
    surface: str = Field(min_length=1)
    entity_type: str = Field(min_length=1)
    language: str = Field(min_length=2)
    context: str = ""
    # Code point offset of the mention inside `context`, when the context contains it.
    context_mention_start: int | None = None
    context_source: ContextSource = "NONE"
    evidence_ids: tuple[str, ...] = ()
    expansions: tuple[SurfaceExpansion, ...] = ()
    hints: tuple[RecordHint, ...] = ()

    def fingerprint(self) -> str:
        return stable_hash(self.model_dump(mode="json"))


def context_window(text: str, start: int, end: int, max_chars: int) -> tuple[str, int]:
    """A window of at most `max_chars` code points centred on [start, end). Returns (window, mention start)."""
    if end - start >= max_chars:
        return text[start:end], 0
    left = max(0, start - (max_chars - (end - start)) // 2)
    right = min(len(text), left + max_chars)
    left = max(0, right - max_chars)
    return text[left:right], start - left


def _check_surface(text: str, start: int, end: int, surface: str, mention_id: str, where: str) -> None:
    if text[start:end] != surface:
        raise ContractViolation(
            f"mention {mention_id}: {where}[{start}:{end}] is {text[start:end]!r}, not the surface {surface!r}"
        )


def requests_from_document_extraction(
    result: DocumentExtraction, *, document_text: str | None = None, max_context_chars: int = 600
) -> list[AlignmentRequest]:
    """Module 2 `ExtractionResult` 2.0 -> one request per exported mention (all are READY_FOR_ALIGNMENT)."""
    mentions = {m.mention_id: m for m in result.mentions}
    spans = {e.evidence_id: e for e in result.evidence_spans}
    expansions: dict[str, list[SurfaceExpansion]] = {}
    for link in result.mention_links:
        target = mentions[link.to_mention_id]
        expansions.setdefault(link.from_mention_id, []).append(
            SurfaceExpansion(surface=target.surface, link_type=link.link_type, mention_id=target.mention_id)
        )
    hints: dict[str, list[RecordHint]] = {}
    for claim in result.claims:
        subj, obj = mentions[claim.subject_mention_id], mentions[claim.object_mention_id]
        hints.setdefault(subj.mention_id, []).append(
            RecordHint(kind="CLAIM", role="SUBJECT", predicate=claim.predicate, other_surface=obj.surface)
        )
        hints.setdefault(obj.mention_id, []).append(
            RecordHint(kind="CLAIM", role="OBJECT", predicate=claim.predicate, other_surface=subj.surface)
        )
    for desc in result.descriptions:
        hints.setdefault(desc.subject_mention_id, []).append(
            RecordHint(kind="DESCRIPTION", role="SUBJECT", predicate=desc.description_type, text=desc.text[:_HINT_TEXT_CHARS])
        )

    out: list[AlignmentRequest] = []
    for m in sorted(result.mentions, key=lambda m: (m.start_char, m.mention_id)):
        source: ContextSource = "NONE"
        context, offset = "", None
        if document_text is not None:
            _check_surface(document_text, m.start_char, m.end_char, m.surface, m.mention_id, "document_text")
            context, offset = context_window(document_text, m.start_char, m.end_char, max_context_chars)
            source = "DOCUMENT_TEXT"
        else:
            covering = [spans[e] for e in m.evidence_ids if spans[e].start_char <= m.start_char and m.end_char <= spans[e].end_char]
            if covering:
                span = min(covering, key=lambda s: (s.end_char - s.start_char, s.evidence_id))
                local_start = m.start_char - span.start_char
                _check_surface(span.quote, local_start, local_start + len(m.surface), m.surface, m.mention_id, "evidence quote")
                context, offset = context_window(span.quote, local_start, local_start + len(m.surface), max_context_chars)
                source = "EVIDENCE_QUOTE"
        out.append(
            AlignmentRequest(
                extraction_run_id=result.extraction_run_id,
                extraction_schema_version="2.0",
                document_version_id=result.document_version_id,
                mention_id=m.mention_id,
                surface=m.surface,
                entity_type=m.entity_type,
                language=m.language,
                context=context,
                context_mention_start=offset,
                context_source=source,
                evidence_ids=tuple(sorted(m.evidence_ids)),
                expansions=tuple(sorted(expansions.get(m.mention_id, []), key=lambda e: (e.link_type, e.mention_id))),
                hints=tuple(hints.get(m.mention_id, [])),
            )
        )
    return out


def requests_from_chunk_extraction(
    extraction: ChunkExtraction, *, chunk_text: str | None = None, max_context_chars: int = 600
) -> list[AlignmentRequest]:
    """Shared `ExtractionResult` 1.0 (one chunk) -> one request per mention."""
    mentions = {m.mention_id: m for m in extraction.mentions}
    hints: dict[str, list[RecordHint]] = {}
    for claim in extraction.claims:
        subj, obj = mentions[claim.subject_mention_id], mentions[claim.object_mention_id]
        hints.setdefault(subj.mention_id, []).append(
            RecordHint(kind="CLAIM", role="SUBJECT", predicate=claim.predicate, other_surface=obj.surface)
        )
        hints.setdefault(obj.mention_id, []).append(
            RecordHint(kind="CLAIM", role="OBJECT", predicate=claim.predicate, other_surface=subj.surface)
        )
    for desc in extraction.descriptions:
        hints.setdefault(desc.subject_mention_id, []).append(
            RecordHint(kind="DESCRIPTION", role="SUBJECT", predicate=desc.description_type, text=desc.text[:_HINT_TEXT_CHARS])
        )
    out: list[AlignmentRequest] = []
    for m in sorted(extraction.mentions, key=lambda m: (m.start_char, m.mention_id)):
        source: ContextSource = "NONE"
        context, offset = "", None
        if chunk_text is not None:
            _check_surface(chunk_text, m.start_char, m.end_char, m.surface, m.mention_id, "chunk_text")
            context, offset = context_window(chunk_text, m.start_char, m.end_char, max_context_chars)
            source = "CHUNK_TEXT"
        out.append(
            AlignmentRequest(
                extraction_run_id=extraction.extraction_run_id,
                extraction_schema_version="1.0",
                document_version_id=extraction.document_version_id,
                mention_id=m.mention_id,
                surface=m.surface,
                entity_type=m.entity_type,
                language=extraction.language.value,
                context=context,
                context_mention_start=offset,
                context_source=source,
                evidence_ids=(m.evidence_id,),
                hints=tuple(hints.get(m.mention_id, [])),
            )
        )
    return out
