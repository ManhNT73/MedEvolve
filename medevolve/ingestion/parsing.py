from __future__ import annotations

import io
import json
import re
import unicodedata
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urljoin

from charset_normalizer import from_bytes
from lxml import etree, html
from pdfminer.pdfexceptions import PDFException
from pdfplumber.utils.exceptions import PdfminerException

from .models import Block, DocumentChunk, ParsedDocument, QualityReport, RawLocator, SourceAdapter, canonical, digest
from .network import AcquisitionError


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", re.sub(r"[\t\r\f\v ]+", " ", text.replace("\xa0", " "))).strip()


def pointer(value, path):
    for part in path.strip("/").split("/") if path not in {"", "/"} else []:
        part = part.replace("~1", "/").replace("~0", "~")
        try:
            value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, ValueError, TypeError):
            return None
    return value


def decode(raw, headers):
    charset = re.search(r"charset=[\"']?([^;\s\"']+)", headers.get("content-type", ""), re.I)
    candidates = [charset[1]] if charset else []
    declared = re.search(br"charset\s*=\s*[\"']?([a-zA-Z0-9_-]+)", raw[:4096])
    if declared:
        candidates.append(declared[1].decode("ascii"))
    candidates.append("utf-8")
    for encoding in candidates:
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            pass
    detected = from_bytes(raw).best()
    if detected is None:
        raise AcquisitionError("DECODE_FAILED")
    return str(detected), detected.encoding


def node_text(node):
    # Preserve visible text, including superscripts and meaningful footnotes.
    return nfc("".join(node.itertext()))


def html_tree(raw, headers):
    text, encoding = decode(raw, headers)
    try:
        return html.fromstring(text, parser=html.HTMLParser(no_network=True)), encoding
    except (etree.ParserError, ValueError) as exc:
        raise AcquisitionError("PARSE_FAILED") from exc


def select(tree, selector):
    try:
        return tree.cssselect(selector)
    except (etree.XPathError, ValueError) as exc:
        raise AcquisitionError("INVALID_SELECTOR") from exc


def parser_version(adapter):
    # Discovery/refresh changes alone do not create parser revisions.
    keys = ("template_id", "document_type", "title_selector", "body_selector", "excluded_selectors", "metadata_selectors", "block_role_selectors", "json_body_pointer", "json_title_pointer", "xml_body_xpath", "next_article_selector", "max_article_pages", "fallback_extractor", "source_timezone")
    value = adapter.model_dump()
    return "parser-v1-" + digest({"code_hash": digest(Path(__file__).read_bytes()), "config": {k: value[k] for k in keys}, "normalization": "nfc-blocks-v1", "fingerprint": "canonical-blocks-v1", "lxml": version("lxml"), "trafilatura": version("trafilatura"), "pdfplumber": version("pdfplumber")})[:20]


def _block(kind, text, uri, path, *, table=None, page=None, bbox=None, section=None):
    return Block(block_id="block_" + digest([uri, path, page, text])[:24], block_type=kind, text=text, section_path=section or [], raw_locator=RawLocator(artifact_uri=uri, kind="pdf_bbox" if page else "json_pointer" if path.startswith("/") and not path.startswith("/html") and not path.startswith("/body") and not path.startswith("/article") else "xpath", path=path, page=page, bbox=bbox), table=table)


def normalize_blocks(blocks):
    offset, parts = 0, []
    section = []
    for index, block in enumerate(blocks):
        block.text = nfc(block.text)
        if block.block_type.startswith("heading"):
            level = int(block.block_type[-1]) if block.block_type[-1].isdigit() else 1
            section = section[:level - 1] + [block.text]
        block.section_path = section.copy()
        block.start_char = offset
        block.end_char = offset + len(block.text)
        parts.append(block.text)
        offset = block.end_char + 2
    return "\n\n".join(parts)


def parse_document(*args, **kwargs) -> ParsedDocument:
    try:
        return _parse_document(*args, **kwargs)
    except AcquisitionError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, etree.Error, PDFException, PdfminerException) as exc:
        raise AcquisitionError("PARSE_FAILED", details={"parser_error": type(exc).__name__}) from exc


def _parse_document(raw: bytes, uri: str, mime: str, headers, adapter: SourceAdapter, language: str, previous_text=None) -> ParsedDocument:
    blocks, refs, metadata = [], [], {"author": None, "publisher": None, "published_at": None, "updated_at_source": None, "provenance": {}, "conflicts": [], "source_timezone": adapter.source_timezone}
    title = None
    reasons = []
    body_link_density = 0.0
    unresolved_fallback = False
    if raw.startswith(b"%PDF") or mime == "application/pdf":
        if not adapter.allow_pdf:
            raise AcquisitionError("UNSUPPORTED_MEDIA")
        import pdfplumber
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            if len(pdf.pages) > adapter.max_pdf_pages:
                raise AcquisitionError("PDF_PAGE_LIMIT")
            title = (pdf.metadata or {}).get("Title") or None
            for index, page in enumerate(pdf.pages):
                text = page.extract_text() or ""
                if not text.strip():
                    reasons.append("OCR_REQUIRED")
                    continue
                # Exclude table bboxes from prose to avoid duplicating cells.
                tables = page.find_tables()
                def outside_tables(obj):
                    return not any(t.bbox[0] <= obj.get("x0", -1) and obj.get("x1", -1) <= t.bbox[2] and t.bbox[1] <= obj.get("top", -1) and obj.get("bottom", -1) <= t.bbox[3] for t in tables)
                items = []
                for line in page.filter(outside_tables).extract_text_lines():
                    if line["text"].strip():
                        items.append(_block("paragraph", nfc(line["text"]), uri, f"page/{index+1}/line/{len(items)}", page=index+1, bbox=[float(line[k]) for k in ("x0", "top", "x1", "bottom")]))
                for table in tables:
                    cells = [[nfc(cell or "") for cell in row] for row in table.extract()]
                    items.append(_block("table", "\n".join(" | ".join(row) for row in cells), uri, f"page/{index+1}/table/{len(items)}", table=cells, page=index+1, bbox=list(table.bbox)))
                blocks.extend(sorted(items, key=lambda b: (b.raw_locator.bbox[1], b.raw_locator.bbox[0])))
            if not blocks:
                reasons.append("OCR_REQUIRED")
    elif mime in {"application/json", "text/json"} or raw.lstrip().startswith(b"{"):
        data = json.loads(raw)
        title = pointer(data, adapter.json_title_pointer)
        body = pointer(data, adapter.json_body_pointer)
        if isinstance(body, str) and body.strip():
            block = _block("paragraph", nfc(body), uri, adapter.json_body_pointer)
            block.raw_locator.kind = "json_pointer"
            blocks.append(block)
        else:
            reasons.append("PARTIAL_CONTENT")
        for key in ("author", "publisher", "published_at", "updated_at_source"):
            if isinstance(data.get(key), str):
                metadata[key] = data[key]
                metadata["provenance"][key] = {"raw": data[key], "path": "/" + key, "artifact_uri": uri}
    elif mime in {"application/xml", "text/xml"} and b"<html" not in raw[:200].lower():
        metadata["format"] = "xml"
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
        tree = etree.fromstring(raw, parser=parser)
        if tree.getroottree().docinfo.doctype:
            raise AcquisitionError("XML_DTD_DENIED")
        for node in tree.xpath(adapter.xml_body_xpath):
            if isinstance(node, etree._Element):
                block = _block("paragraph", node_text(node), uri, tree.getroottree().getpath(node))
                block.raw_locator.kind = "xpath"
                blocks.append(block)
        titles = tree.xpath("//title/text()")
        title = titles[0] if titles else None
    elif mime in {"text/html", "application/xhtml+xml", ""}:
        tree, encoding = html_tree(raw, headers)
        metadata["charset"] = encoding
        full_text = node_text(tree)
        if re.search(r"captcha|verify you are human|access denied|请完成验证", full_text[:3000], re.I):
            reasons.append("ACCESS_BLOCKED")
        titles = select(tree, adapter.title_selector)
        title = node_text(titles[0]) if titles else None
        for key, selector in adapter.metadata_selectors.items():
            nodes = select(tree, selector)
            if nodes:
                val = nodes[0].get("datetime") or nodes[0].get("content") or node_text(nodes[0])
                metadata[key] = val
                metadata["provenance"][key] = {"raw": val, "path": tree.getroottree().getpath(nodes[0]), "artifact_uri": uri, "precision": "date" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val) else "unverified"}
        for script in tree.xpath('//script[@type="application/ld+json"]'):
            try:
                data = json.loads(script.text or "")
            except (ValueError, TypeError):
                continue
            objects = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
            for obj in objects:
                if not isinstance(obj, dict):
                    continue
                for key, ld_key in {"published_at": "datePublished", "updated_at_source": "dateModified", "author": "author", "publisher": "publisher"}.items():
                    value = obj.get(ld_key)
                    if isinstance(value, dict):
                        value = value.get("name")
                    if not isinstance(value, str):
                        continue
                    if metadata.get(key) and metadata[key] != value:
                        metadata["conflicts"].append({"field": key, "value": value, "path": tree.getroottree().getpath(script)})
                    elif metadata.get(key) is None:
                        metadata[key] = value
                        metadata["provenance"][key] = {"raw": value, "path": tree.getroottree().getpath(script), "artifact_uri": uri, "method": "jsonld"}
        bodies = select(tree, adapter.body_selector)
        fallback = False
        if not bodies and adapter.fallback_extractor:
            import trafilatura
            extraction = trafilatura.extract(raw, output_format="xml", include_comments=False, include_tables=True)
            if extraction:
                extracted = etree.fromstring(extraction.encode())
                for item in extracted.xpath("//p|//head|//item"):
                    text = node_text(item)
                    matches = [n for n in tree.xpath("//p|//h1|//h2|//h3|//li") if node_text(n) == text]
                    if len(matches) == 1:
                        blocks.append(_block("paragraph", text, uri, tree.getroottree().getpath(matches[0])))
                    elif text:
                        unresolved_fallback = True
                fallback = True
                reasons.append("TEMPLATE_REVIEW")
        if not bodies and not blocks:
            reasons.append("JS_SHELL_WITHOUT_BODY" if tree.xpath('//*[@id="__next" or @id="app" or @id="root"]') else "EMPTY_BODY")
        elif bodies:
            if len(bodies) != 1:
                reasons.append("STRUCTURE_REVIEW")
            body = bodies[0]
            excluded = set()
            role_nodes = {role: set(select(body, selector)) for role, selector in adapter.block_role_selectors.items()}
            for selector in adapter.excluded_selectors + ["script", "style", "noscript"]:
                for node in select(body, selector):
                    excluded.update(node.iter())
            visible = [n for n in body.iter() if n not in excluded]
            total = sum(len(n.text or "") + len(n.tail or "") for n in visible)
            link_chars = sum(len(node_text(n)) for n in visible if n.tag == "a")
            body_link_density = link_chars / max(1, total)
            for node in visible:
                if not isinstance(node.tag, str):
                    continue
                tag = node.tag.lower()
                if any(parent.tag in {"table", "li", "blockquote", "p", "dt", "dd"} for parent in node.iterancestors() if parent is not body):
                    continue
                if tag not in {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "table", "figcaption", "blockquote", "dt", "dd", "pre"}:
                    continue
                text = node_text(node)
                if not text:
                    continue
                cells = None
                if tag == "table":
                    for caption in node.xpath("./caption"):
                        caption_block = _block("caption", node_text(caption), uri, tree.getroottree().getpath(caption))
                        caption_block.raw_locator.kind = "xpath"
                        blocks.append(caption_block)
                    cells = [[node_text(cell) for cell in row.xpath("./th|./td")] for row in node.xpath(".//tr")]
                    text = "\n".join(" | ".join(row) for row in cells)
                    # rowspan/colspan need a template-specific rectangular mapping.
                    if node.xpath('.//*[@rowspan or @colspan]'):
                        reasons.append("STRUCTURE_REVIEW")
                kind = "heading" + tag[1] if re.fullmatch(r"h[1-6]", tag) else "table" if tag == "table" else "paragraph"
                block = _block(kind, text, uri, tree.getroottree().getpath(node), table=cells)
                if tag != "table" and not re.fullmatch(r"h[1-6]", tag):
                    for role, matched in role_nodes.items():
                        if node in matched or any(parent in matched for parent in node.iterancestors()):
                            block.block_type = role
                            break
                block.raw_locator.kind = "xpath"
                blocks.append(block)
            # Bare text containers are valid but require explicit adapter confirmation.
            if not blocks and node_text(body):
                block = _block("paragraph", node_text(body), uri, tree.getroottree().getpath(body))
                block.raw_locator.kind = "xpath"
                blocks.append(block)
            refs = [n.get("href") for n in body.xpath(".//a[@href]") if n not in excluded]
        if fallback and tree.xpath("//table"):
            reasons.append("STRUCTURE_REVIEW")
        html_language = tree.get("lang")
        if html_language:
            metadata["declared_language"] = html_language
    else:
        raise AcquisitionError("UNSUPPORTED_MEDIA")
    if unresolved_fallback:
        reasons.append("LOCATOR_UNRESOLVED")
    text = normalize_blocks(blocks)
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-zÀ-ỹ]", text))
    detected = "zh" if cjk > latin else "vi" if re.search(r"[À-ỹđĐ]", text) else "unknown"
    if detected == "unknown" or (language != "mixed" and detected != language):
        reasons.append("LANGUAGE_REVIEW")
    if not title:
        reasons.append("TITLE_MISSING")
    if not text:
        reasons.append("EMPTY_BODY")
    if len(text) < adapter.min_body_chars:
        reasons.append("PARTIAL_CONTENT")
    if text.count("\ufffd") / max(1, len(text)) > adapter.max_replacement_ratio:
        reasons.append("DECODE_FAILED")
    if body_link_density > adapter.max_link_density:
        reasons.append("BOILERPLATE_SUSPECTED")
    if previous_text and len(text) / max(1, len(previous_text)) < adapter.min_previous_content_ratio:
        reasons.append("PARSE_REGRESSION_SUSPECTED")
    for heading in adapter.required_headings:
        if not any(b.block_type.startswith("heading") and nfc(heading) == b.text for b in blocks):
            reasons.append("INCOMPLETE_PARSE")
    if not adapter.quality_profile_approved:
        reasons.append("QUALITY_PROFILE_UNCALIBRATED")
    if adapter.document_type == "qa" and not {"question", "answer"}.issubset({b.block_type for b in blocks}):
        reasons.append("QA_STRUCTURE_UNRESOLVED")
    for block in blocks:
        if text[block.start_char:block.end_char] != block.text:
            reasons.append("LOCATOR_UNRESOLVED")
    if reasons:
        status = "FAIL" if any(r in reasons for r in ("EMPTY_BODY", "ACCESS_BLOCKED", "DECODE_FAILED")) else "REVIEW"
    else:
        status = "PASS"
    return ParsedDocument(title=nfc(title) if isinstance(title, str) else None, language=detected if detected != "unknown" else language, document_type=adapter.document_type, metadata=metadata, blocks=blocks, text=text, outbound_references=refs, quality_report=QualityReport(gate_status=status, reasons=sorted(set(reasons)), measures={"characters": len(text), "blocks": len(blocks), "tables": sum(b.table is not None for b in blocks), "link_density": body_link_density, "detected_language": detected, "locators": len(blocks)}))


def content_hash(parsed):
    return digest({"title": parsed.title, "language": parsed.language, "document_type": parsed.document_type, "blocks": [{"type": b.block_type, "text": b.text, "section": b.section_path, "table": b.table} for b in parsed.blocks], "metadata": {k: parsed.metadata.get(k) for k in ("author", "publisher", "published_at", "updated_at_source")}})


def verify_locators(parsed, artifacts):
    for block in parsed.blocks:
        loc = block.raw_locator
        raw = artifacts.read(loc.artifact_uri)
        if parsed.text[block.start_char:block.end_char] != block.text:
            raise AcquisitionError("OFFSET_MISMATCH")
        if loc.kind == "xpath":
            if parsed.metadata.get("format") == "xml":
                tree = etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, no_network=True))
            else:
                tree, _ = html_tree(raw, {"content-type": "text/html; charset=" + parsed.metadata.get("charset", "utf-8")})
            nodes = tree.xpath(loc.path)
            if len(nodes) != 1:
                raise AcquisitionError("LOCATOR_UNRESOLVED")
            if block.table is not None:
                actual = [[node_text(c) for c in row.xpath("./th|./td")] for row in nodes[0].xpath(".//tr")]
                actual_text = nfc("\n".join(" | ".join(row) for row in actual))
            else:
                actual_text = node_text(nodes[0])
            if actual_text != block.text:
                # A locator over excluded descendants cannot claim an exact quote.
                raise AcquisitionError("LOCATOR_UNRESOLVED")
        elif loc.kind == "json_pointer":
            if nfc(str(pointer(json.loads(raw), loc.path))) != block.text:
                raise AcquisitionError("LOCATOR_UNRESOLVED")
        else:
            import pdfplumber
            with pdfplumber.open(io.BytesIO(raw)) as pdf:
                if loc.page is None or loc.bbox is None or not 1 <= loc.page <= len(pdf.pages):
                    raise AcquisitionError("LOCATOR_UNRESOLVED")
                page = pdf.pages[loc.page - 1].crop(tuple(loc.bbox))
                if block.table is not None:
                    if not any([[nfc(c or "") for c in row] for row in t] == block.table for t in page.extract_tables()):
                        raise AcquisitionError("LOCATOR_UNRESOLVED")
                else:
                    quote = nfc(page.extract_text() or "")
                    if block.text not in quote:
                        raise AcquisitionError("LOCATOR_UNRESOLVED")


def chunks(parsed, version_id, parser, *, max_chars=6000):
    # Character cap is a storage bound, not an LLM token budget. Model context is
    # checked separately at the provider boundary. Never invent source offsets.
    for block in parsed.blocks:
        ranges = [(block.start_char, block.end_char)]
        context = []
        if block.table is not None and len(block.text) > max_chars and len(block.table) > 1:
            lines = block.text.split("\n")
            header_end = block.start_char + len(lines[0])
            context = [(block.start_char, header_end)]
            ranges = []
            start = header_end + 1
            cursor = start
            for line in lines[1:]:
                end = cursor + len(line)
                if end - start > max_chars and cursor > start:
                    ranges.append((start, cursor - 1))
                    start = cursor
                cursor = end + 1
            if cursor - 1 > start:
                ranges.append((start, cursor - 1))
        if block.table is None and len(block.text) > max_chars:
            ranges = []
            start = block.start_char
            for match in re.finditer(r".*?(?:[。！？!?](?:\s|$)?|\.\s+|$)", block.text, re.S):
                end = block.start_char + match.end()
                if end > start and end - start >= max_chars:
                    ranges.append((start, end))
                    start = end
            if start < block.end_char:
                ranges.append((start, block.end_char))
        for start, end in ranges:
            text = parsed.text[start:end]
            yield DocumentChunk(chunk_id="chunk_" + digest([version_id, start, end, text])[:24], document_version_id=version_id, section_path=block.section_path, text=text, language=parsed.language, start_char=start, end_char=end, raw_locator=block.raw_locator, parser_version=parser, text_hash=digest(text), block_ids=[block.block_id], context_ranges=context)
