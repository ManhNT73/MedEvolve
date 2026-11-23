"""Exact occurrence resolution. A match is not an entailment verdict."""
from medevolve.ingestion.models import digest
from .errors import ExtractionError
from .models import EvidenceLocator, EvidenceSpan


def locator_for(block, parser_version):
    raw = block.raw_locator
    return EvidenceLocator(artifact_uri=raw.artifact_uri, type={"xpath": "XPATH", "json_pointer": "JSON_POINTER", "pdf_bbox": "PAGE_BBOX"}[raw.kind], value=raw.path, parser_version=parser_version, mapping_version="m1-normalized-ranges-v1", page=raw.page, bbox=raw.bbox)


def document_span(unit, unit_start, unit_end):
    if unit_start < 0 or unit_end <= unit_start:
        raise ExtractionError("SPAN_BOUNDS_INVALID")
    for segment in unit.segments:
        if segment.unit_start <= unit_start and unit_end <= segment.unit_end:
            start = segment.document_start + unit_start - segment.unit_start
            return start, start + unit_end - unit_start
    raise ExtractionError("SPAN_CROSSES_UNMAPPED_SEGMENT")


def resolve_quote(verified, unit, hint):
    if unit.document_version_id != verified.event.document_version_id:
        raise ExtractionError("CROSS_VERSION_REFERENCE")
    matches, exact_range_matches = set(), set()
    for segment in unit.segments:
        from .context import range_id
        if hint.range_id is not None and hint.range_id != range_id(unit, segment):
            continue
        if hint.block_id is not None and hint.block_id != segment.block_id:
            continue
        text = verified.parsed.text[segment.document_start:segment.document_end]
        offset = 0
        while (position := text.find(hint.quote, offset)) >= 0:
            end = position + len(hint.quote)
            exact_range_matches.add((segment.document_start+position,segment.document_start+end,segment.block_id))
            if (hint.left_context is None or text[:position].endswith(hint.left_context)) and (hint.right_context is None or text[end:].startswith(hint.right_context)):
                matches.add((segment.document_start + position, segment.document_start + end, segment.block_id))
            offset = position + 1
    # An explicit runtime range uniquely identifies an exact quote without
    # model-written context hints. Repeated quotes inside that range still need
    # valid disambiguation; no fuzzy text or cross-range matching is permitted.
    if not matches and hint.range_id is not None and len(exact_range_matches) == 1:
        return next(iter(exact_range_matches))
    if not matches:
        raise ExtractionError("EVIDENCE_NOT_FOUND", details={"source_hint":hint.model_dump()})
    if len(matches) != 1:
        raise ExtractionError("SPAN_AMBIGUOUS", details={"source_hint":hint.model_dump()})
    return next(iter(matches))


def evidence_for(verified, unit, hint):
    start, end, block_id = resolve_quote(verified, unit, hint)
    block = next(b for b in verified.parsed.blocks if b.block_id == block_id)
    locator = locator_for(block, verified.event.parser_version)
    if block.table is not None:
        from .context import cell_locator
        locator = cell_locator(verified, block, start, end)
    key = [verified.event.document_version_id, start, end, digest(hint.quote)]
    origin_chunks = sorted({unit.primary_chunk_id, *[c.chunk_id for c in verified.chunks if c.start_char <= start and end <= c.end_char]})
    return EvidenceSpan(evidence_id="ev_" + digest(key)[:32], document_version_id=verified.event.document_version_id, start_char=start, end_char=end, quote=hint.quote, quote_hash=digest(hint.quote), origin_chunk_ids=origin_chunks, block_ids=[block_id], raw_locators=[locator])
