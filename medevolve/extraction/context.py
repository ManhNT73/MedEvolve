"""Bounded same-version context and exact mappings for simple HTML tables."""
import re
from medevolve.ingestion.models import digest
from medevolve.ingestion.parsing import html_tree, node_text
from .errors import ExtractionError
from .models import EvidenceLocator, UnitSegment


def range_id(unit, segment):
    return "range_" + digest([unit.document_version_id, segment.block_id, segment.document_start, segment.document_end])[:24]


def _require_table(condition):
    if condition:
        raise ExtractionError("TABLE_CONTEXT_INCOMPLETE")


def table_cells(verified, block):
    if block.table is None or block.raw_locator.kind != "xpath":
        raise ExtractionError("TABLE_CONTEXT_INCOMPLETE")
    # Table reconstruction uses only the captured artifact, never a network URL.
    tree, _ = html_tree(verified._artifacts.read(block.raw_locator.artifact_uri), {"content-type": "text/html; charset=" + verified.parsed.metadata.get("charset", "utf-8")})
    nodes = tree.xpath(block.raw_locator.path)
    _require_table(len(nodes) != 1)
    node = nodes[0]
    _require_table(node.tag.lower() != "table" or bool(node.xpath(".//table|.//*[@rowspan or @colspan or @headers]|.//sup|.//a[starts-with(@href,'#')]")))
    rows = node.xpath(".//tr")
    matrix = [[node_text(c) for c in row.xpath("./th|./td")] for row in rows]
    _require_table(matrix != block.table or not rows or len(matrix[0]) < 2 or not all(c.tag.lower() == "th" and node_text(c) for c in rows[0].xpath("./th|./td")))
    _require_table(any(len(row) != len(matrix[0]) for row in matrix))
    result, offset = [], block.start_char
    for row_index, row in enumerate(rows):
        for column, cell in enumerate(row.xpath("./th|./td")):
            text = matrix[row_index][column]
            if text:
                result.append({"row": row_index, "column": column, "header": cell.tag.lower() == "th", "text": text, "start": offset, "end": offset + len(text), "xpath": tree.getroottree().getpath(cell), "block_id": block.block_id})
            offset += len(text) + (3 if column < len(matrix[0]) - 1 else 0)
        if row_index < len(rows) - 1:
            offset += 1
    _require_table(offset != block.end_char or any(verified.parsed.text[c["start"]:c["end"]] != c["text"] for c in result))
    return result


def cell_locator(verified, block, start, end):
    cells = [c for c in table_cells(verified, block) if c["start"] <= start and end <= c["end"]]
    if len(cells) != 1:
        raise ExtractionError("TABLE_EVIDENCE_NOT_CELL")
    return EvidenceLocator(artifact_uri=block.raw_locator.artifact_uri, type="TABLE_CELL", value=cells[0]["xpath"], parser_version=verified.event.parser_version, mapping_version="html-table-cells-v1")


def assemble(verified, unit, ranges):
    pieces, segments, used, offset = [], [], set(), 0
    # Primary wins when the same source range is also supplied as context.
    for start, end, role, block_id in sorted(ranges, key=lambda r: (r[0], r[1], r[2] != "PRIMARY")):
        if (start, end, block_id) in used or end <= start:
            continue
        used.add((start, end, block_id))
        if pieces:
            pieces.append("\n\n")
            offset += 2
        text = verified.parsed.text[start:end]
        pieces.append(text)
        segments.append(UnitSegment(unit_start=offset, unit_end=offset + len(text), document_start=start, document_end=end, role=role, block_id=block_id))
        offset += len(text)
    text = "".join(pieces)
    return unit.model_copy(update={"text": text, "text_hash": digest(text), "segments": segments})


def prepare_table(verified, unit):
    table_blocks = [b for b in verified.parsed.blocks if b.table is not None and any(s.block_id == b.block_id and s.role == "PRIMARY" for s in unit.segments)]
    if len(table_blocks) != 1:
        raise ExtractionError("TABLE_CONTEXT_INCOMPLETE")
    block = table_blocks[0]
    cells = table_cells(verified, block)
    primary = [(s.document_start, s.document_end) for s in unit.segments if s.role == "PRIMARY"]
    selected_rows = {c["row"] for c in cells if any(start <= c["start"] and c["end"] <= end for start, end in primary)}
    selected = [c for c in cells if c["row"] == 0 or c["row"] in selected_rows]
    ranges = [(c["start"], c["end"], "PRIMARY" if any(start <= c["start"] and c["end"] <= end for start, end in primary) else "CONTEXT", c["block_id"]) for c in selected]
    # Captions/explicit footnotes are scoped by their raw table locator. Generic
    # neighboring prose is not silently treated as a footnote for every row.
    for candidate in verified.parsed.blocks:
        if candidate.block_type in {"caption", "footnote"} and candidate.raw_locator.artifact_uri == block.raw_locator.artifact_uri and candidate.raw_locator.path.startswith(block.raw_locator.path + "/"):
            ranges.append((candidate.start_char, candidate.end_char, "CONTEXT", candidate.block_id))
    mapped = assemble(verified,unit,ranges)
    for cell in selected:
        segment = next(s for s in mapped.segments if s.block_id == cell["block_id"] and s.document_start == cell["start"] and s.document_end == cell["end"])
        cell["source_hint"] = {"quote":cell["text"],"block_id":cell["block_id"],"range_id":range_id(mapped,segment),"left_context":None,"right_context":None}
    return mapped, {"table_id": block.block_id, "cells": selected, "required_relations":table_relations(verified,mapped)}


def table_relations(verified,unit):
    """Source-header obligations for explicit flat disease/symptom tables."""
    required = []
    for block in verified.parsed.blocks:
        if block.table is None or not any(s.block_id == block.block_id for s in unit.segments):
            continue
        cells = table_cells(verified,block)
        subjects = [c for c in cells if c['row']==0 and c['text'].casefold() in {'疾病','病种','bệnh'}]
        objects = [c for c in cells if c['row']==0 and c['text'].casefold() in {'症状','triệu chứng'}]
        if len(subjects)!=1 or len(objects)!=1:
            continue
        for row in sorted({c['row'] for c in cells if c['row']>0}):
            subject = next((c for c in cells if c['row']==row and c['column']==subjects[0]['column']),None)
            obj = next((c for c in cells if c['row']==row and c['column']==objects[0]['column']),None)
            if not subject or not obj or not all(any(s.role=='PRIMARY' and s.document_start<=c['start'] and c['end']<=s.document_end for s in unit.segments) for c in (subject,obj)):
                continue
            def hint(cell):
                segment = next(s for s in unit.segments if s.block_id==block.block_id and s.document_start<=cell['start'] and cell['end']<=s.document_end)
                return {'quote':cell['text'],'block_id':block.block_id,'range_id':range_id(unit,segment),'left_context':None,'right_context':None}
            required.append({'table_id':block.block_id,'row':row,'predicate':'HAS_SYMPTOM','subject':hint(subject),'object':hint(obj),'header_evidence':hint(objects[0]),'subject_start':subject['start'],'subject_end':subject['end'],'object_start':obj['start'],'object_end':obj['end'],'interpretation':'The explicit disease and symptom column headers associate these cells within this same row. Preserve every row and all population/age/caption constraints; do not infer links across rows.'})
    return required


def expand_context(verified, unit, kind, requested_blocks):
    blocks = verified.parsed.blocks
    start = min(s.document_start for s in unit.segments if s.role == "PRIMARY")
    end = max(s.document_end for s in unit.segments if s.role == "PRIMARY")
    if kind == "TABLE_CONTEXT":
        allowed = {s.block_id for s in unit.segments if s.role == "PRIMARY"}
        if not requested_blocks or not set(requested_blocks).issubset(allowed):
            raise ExtractionError("CONTEXT_SCOPE_DENIED")
        expanded, _ = prepare_table(verified, unit)
        return expanded
    if kind == "PREVIOUS_PARAGRAPH":
        candidates = [b for b in blocks if b.block_type == "paragraph" and b.end_char <= start and b.section_path == unit.section_path][-1:]
    elif kind == "NEXT_PARAGRAPH":
        candidates = [b for b in blocks if b.block_type == "paragraph" and b.start_char >= end and b.section_path == unit.section_path][:1]
    elif kind == "HEADING":
        candidates = [b for b in blocks if b.block_type.startswith("heading") and b.end_char <= start and unit.section_path[:len(b.section_path)] == b.section_path][-1:]
    else:
        raise ExtractionError("CONTEXT_SCOPE_DENIED")
    if not candidates or not set(requested_blocks).issubset({b.block_id for b in candidates}):
        raise ExtractionError("CONTEXT_SCOPE_DENIED")
    ranges = [(s.document_start, s.document_end, s.role, s.block_id) for s in unit.segments]
    ranges.extend((b.start_char, b.end_char, "CONTEXT", b.block_id) for b in candidates)
    return assemble(verified, unit, ranges)


def context_options(verified, unit):
    start = min(s.document_start for s in unit.segments if s.role == "PRIMARY")
    end = max(s.document_end for s in unit.segments if s.role == "PRIMARY")
    blocks = verified.parsed.blocks
    options = {"PREVIOUS_PARAGRAPH": [b.block_id for b in blocks if b.block_type == "paragraph" and b.end_char <= start and b.section_path == unit.section_path][-1:], "NEXT_PARAGRAPH": [b.block_id for b in blocks if b.block_type == "paragraph" and b.start_char >= end and b.section_path == unit.section_path][:1], "HEADING": [b.block_id for b in blocks if b.block_type.startswith("heading") and b.end_char <= start and unit.section_path[:len(b.section_path)] == b.section_path][-1:]}
    if "TABLE" in unit.obligations:
        options["TABLE_CONTEXT"] = list(dict.fromkeys(s.block_id for s in unit.segments if s.role == "PRIMARY"))
    return options


def check_table_rows(verified, unit, records, *, require_relations=True):
    blocks = {b.block_id: b for b in verified.parsed.blocks if b.table is not None}
    cells = [c for block in blocks.values() if any(s.block_id == block.block_id for s in unit.segments) for c in table_cells(verified, block)]
    mentions = {m.mention_id: m for m in records.mentions}
    evidence = {e.evidence_id: e for e in records.evidence_spans}
    for required in table_relations(verified,unit) if require_relations else []:
        if not any(c.predicate==required['predicate'] and required['subject_start']<=mentions[c.subject_mention_id].start_char and mentions[c.subject_mention_id].end_char<=required['subject_end'] and required['object_start']<=mentions[c.object_mention_id].start_char and mentions[c.object_mention_id].end_char<=required['object_end'] for c in records.claims):
            raise ExtractionError('SEMANTIC_COVERAGE_UNRESOLVED',details={'required_table_relation':required})
    for claim in records.claims:
        args = [mentions[claim.subject_mention_id], mentions[claim.object_mention_id]]
        rows = {(c["block_id"], c["row"]) for m in args for c in cells if c["row"] > 0 and c["start"] <= m.start_char and m.end_char <= c["end"]}
        if len(rows) > 1:
            raise ExtractionError("TABLE_ROW_CONFLICT")
        if rows:
            headers = {(c["block_id"], c["column"]): c["text"].casefold() for c in cells if c["row"] == 0}
            header_types = {"适用人群": "POPULATION", "人群": "POPULATION", "年龄": "AGE", "剂量": "DOSE", "đối tượng": "POPULATION", "quần thể": "POPULATION", "tuổi": "AGE", "liều": "DOSE"}
            for cell in cells:
                qtype = header_types.get(headers.get((cell["block_id"], cell["column"])))
                if (cell["block_id"], cell["row"]) in rows and qtype:
                    if not any(q.type == qtype and cell["text"] in q.surface and any(evidence[e].start_char <= cell["start"] and cell["end"] <= evidence[e].end_char for e in q.evidence_ids) for q in claim.qualifiers):
                        raise ExtractionError("QUALIFIER_DROPPED",details={'required_qualifier_type':qtype,'required_source_text':cell['text'],'table_id':cell['block_id'],'row':cell['row']})
            for link in claim.evidence_links:
                ev = evidence[link.evidence_id]
                linked = {(c["block_id"], c["row"]) for c in cells if c["row"] > 0 and c["start"] <= ev.start_char and ev.end_char <= c["end"]}
                if linked and linked != rows:
                    raise ExtractionError("TABLE_ROW_CONFLICT")
        for segment in unit.segments:
            block = next(b for b in verified.parsed.blocks if b.block_id == segment.block_id)
            if block.block_type != "caption":
                continue
            for numeric in re.findall(r"(?:[<>≤≥]\s*)?\d+(?:[.,]\d+)?\s*(?:mg|岁|tuổi|%)", block.text):
                if not any(numeric in q.surface for q in claim.qualifiers):
                    raise ExtractionError("QUALIFIER_DROPPED",details={'required_caption_constraint':numeric,'caption_block_id':block.block_id,'caption_text':block.text})
