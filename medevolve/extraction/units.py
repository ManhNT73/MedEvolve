"""Deterministic primary ownership and one-to-one maps; never rewrites M1 chunks."""
from medevolve.ingestion.models import digest
from .errors import ExtractionError
from .models import ExtractionUnit, UnitSegment


def subtract(start, end, owned):
    cursor = start
    result = []
    for left, right in sorted(owned):
        if right <= cursor:
            continue
        if left >= end:
            break
        if left > cursor:
            result.append((cursor, min(left, end)))
        cursor = max(cursor, right)
    if cursor < end:
        result.append((cursor, end))
    return result


def packed_groups(chunks, pack_bytes, table_blocks=frozenset()):
    """Consecutive chunks of one section, as long as their texts fit in `pack_bytes` UTF-8 bytes together.

    M1 makes one chunk per block (paragraph, heading, list item), so a 5k-character article is 30-70
    chunks; one unit per chunk is 2 model calls per paragraph. Table chunks and chunks with context
    ranges (split tables) stay alone; a chunk larger than the budget is a unit of its own."""
    def alone(chunk):
        return bool(chunk.context_ranges) or bool(set(chunk.block_ids) & table_blocks)

    groups, size = [], 0
    for chunk in chunks:
        cost = len(chunk.text.encode("utf-8")) + 2
        last = groups[-1] if groups else None
        if (last is not None and not alone(chunk) and not alone(last[-1]) and last[0].section_path == chunk.section_path
                and size + cost <= pack_bytes):
            last.append(chunk)
            size += cost
        else:
            groups.append([chunk])
            size = cost
    return groups


def build_units(verified, run_id, *, pack_bytes=None):
    """One unit per M1 chunk, or (with `pack_bytes`, profile `unit_packing: SECTION`) one unit per run of
    consecutive chunks of the same section (`packed_groups`). Either way every character is owned by
    exactly one unit as PRIMARY and segments map 1:1 onto the normalized text."""
    owned, units = [], []
    tables = frozenset(b.block_id for b in verified.parsed.blocks if b.table is not None)
    groups = packed_groups(verified.chunks, pack_bytes, tables) if pack_bytes else [[chunk] for chunk in verified.chunks]
    for group in groups:
        chunk = group[0]
        primary = []
        for member in group:
            primary.extend(subtract(member.start_char, member.end_char, owned + primary))
        if not primary:
            continue
        context = []
        for member in group:
            context.extend(subtract(member.start_char, member.end_char, primary))
            context.extend(member.context_ranges)
        ranges = [(start, end, "PRIMARY") for start, end in primary]
        seen = list(primary)
        for start, end in context:
            fresh = subtract(start, end, seen)
            ranges.extend((left, right, "CONTEXT") for left, right in fresh)
            seen.extend(fresh)
        pieces, segments, cursor = [], [], 0
        for start, end, role in sorted(ranges):
            for block in verified.parsed.blocks:
                left, right = max(start, block.start_char), min(end, block.end_char)
                if right <= left:
                    continue
                if pieces:
                    pieces.append("\n\n")
                    cursor += 2
                text = verified.parsed.text[left:right]
                pieces.append(text)
                segments.append(UnitSegment(unit_start=cursor, unit_end=cursor + len(text), document_start=left, document_end=right, role=role, block_id=block.block_id))
                cursor += len(text)
        text = "".join(pieces)
        key = digest({"primary_chunk_id": chunk.chunk_id, "segments": [s.model_dump() for s in segments], "text_hash": digest(text)})
        obligations = ["MENTION", "DESCRIPTION", "CLAIM", "ASSERTION"]
        if any(b.table is not None and any(s.role == "PRIMARY" and s.block_id == b.block_id for s in segments) for b in verified.parsed.blocks):
            obligations.append("TABLE")
        units.append(ExtractionUnit(unit_id="unit_" + digest([run_id, key])[:32], unit_key=key, document_version_id=chunk.document_version_id, primary_chunk_id=chunk.chunk_id, language=chunk.language, section_path=chunk.section_path, text=text, segments=segments, text_hash=digest(text), obligations=obligations))
        owned.extend(primary)
    if not units:
        raise ExtractionError("INPUT_CHUNKS_MISSING")
    for unit in units:
        for segment in unit.segments:
            if unit.text[segment.unit_start:segment.unit_end] != verified.parsed.text[segment.document_start:segment.document_end]:
                raise ExtractionError("INPUT_MAPPING_INVALID")
    return units
