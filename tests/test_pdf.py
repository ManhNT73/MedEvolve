import pytest

from medevolve.ingestion.network import AcquisitionError
from medevolve.ingestion.parsing import parse_document, verify_locators


def pdf_bytes(text=True):
    stream = b"BT /F1 12 Tf 40 700 Td (Source text about health and symptoms with a stable reading order.) Tj ET" if text else b""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>", b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", b"<< /Title (Synthetic PDF) >>"]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(str(index).encode() + b" 0 obj\n" + obj + b"\nendobj\n")
    xref = len(output)
    output.extend(b"xref\n0 7\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010} 00000 n \n".encode())
    output.extend(f"trailer\n<< /Size 7 /Root 1 0 R /Info 6 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return bytes(output)


def test_m1_at_08_pdf_text_layer_has_verifiable_bbox(lab):
    _, pipeline, _, adapter = lab
    raw = pdf_bytes()
    uri = pipeline.artifacts.put(raw)
    parsed = parse_document(raw, uri, "application/pdf", {}, adapter, "vi")
    assert parsed.title == "Synthetic PDF"
    assert parsed.blocks and parsed.blocks[0].raw_locator.bbox
    verify_locators(parsed, pipeline.artifacts)
    # ASCII fixture is not silently accepted as a verified Vietnamese document.
    assert "LANGUAGE_REVIEW" in parsed.quality_report.reasons


def test_m1_at_08_pdf_without_text_requires_ocr(lab):
    _, pipeline, _, adapter = lab
    raw = pdf_bytes(text=False)
    parsed = parse_document(raw, pipeline.artifacts.put(raw), "application/pdf", {}, adapter, "zh")
    assert "OCR_REQUIRED" in parsed.quality_report.reasons
    assert parsed.quality_report.gate_status != "PASS"


def test_bad_pdf_becomes_structured_parse_error(lab):
    _, pipeline, _, adapter = lab
    raw = b"%PDF-invalid"
    with pytest.raises(AcquisitionError, match="PARSE_FAILED"):
        parse_document(raw, pipeline.artifacts.put(raw), "application/pdf", {}, adapter, "vi")
