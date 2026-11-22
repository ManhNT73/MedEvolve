import json
from pathlib import Path

import pytest

from medevolve.ingestion.network import render
from medevolve.ingestion.parsing import chunks, parse_document, verify_locators


def test_m1_at_07_real_browser_render_and_subrequest_budget(lab, monkeypatch):
    local = Path(__file__).resolve().parents[1] / "data/browsers"
    if local.is_dir():
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(local))
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Install Playwright Chromium to run browser integration test")
    env, pipeline, source, adapter = lab
    adapter.render_wait_selector = "article"
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    try:
        first = fetcher.fetch(env.base + "/shell")
        rendered = render(fetcher, first, adapter)
        assert rendered["result_code"] == "RENDERED"
        assert rendered["raw_uri"] != first["raw_uri"]
        assert len(rendered["component_artifacts"]) >= 2
        assert pipeline.process_fetch(run, rendered, adapter, component_artifacts=[first["raw_uri"]]) == "VERSION_CREATED"
        assert json.loads(pipeline.run(run)["budget"])["requests"] >= 4
        env.revision = 2
        second = render(fetcher, first, adapter)
        assert pipeline.process_fetch(run, second, adapter, component_artifacts=[first["raw_uri"]]) == "VERSION_CREATED"
        assert len(pipeline.state.rows("SELECT * FROM document_versions")) == 2
        assert "/api/body" in env.requests
    finally:
        fetcher.close()


def test_m1_at_08_qa_roles_and_table_caption(lab):
    _, pipeline, _, adapter = lab
    raw = ('<html><meta charset="utf-8"><h1>Hỏi đáp bệnh</h1><article><div class="question"><p>Bệnh có gây sốt ở trẻ em không?</p></div><div class="answer"><p>Bệnh có thể gây sốt. Cần theo dõi dấu hiệu bất thường.</p></div><table><caption>Đơn vị xét nghiệm</caption><tr><th>Chỉ số</th><th>Đơn vị</th></tr><tr><td>5</td><td>µg/mL</td></tr></table></article></html>').encode()
    adapter.document_type = "qa"
    adapter.block_role_selectors = {"question": ".question", "answer": ".answer"}
    parsed = parse_document(raw, pipeline.artifacts.put(raw), "text/html", {}, adapter, "vi")
    assert parsed.quality_report.gate_status == "PASS"
    assert [b.block_type for b in parsed.blocks] == ["question", "answer", "caption", "table"]
    verify_locators(parsed, pipeline.artifacts)
    adapter.block_role_selectors = {}
    invalid = parse_document(raw, pipeline.artifacts.put(raw), "text/html", {}, adapter, "vi")
    assert "QA_STRUCTURE_UNRESOLVED" in invalid.quality_report.reasons


def test_m1_at_09_large_table_keeps_header_as_source_context(lab):
    _, pipeline, _, adapter = lab
    rows = "".join(f"<tr><td>{i}</td><td>µg/mL</td></tr>" for i in range(100))
    raw = f'<html><meta charset="utf-8"><h1>Bệnh và chỉ số</h1><article><p>Bệnh có thể gây sốt ở trẻ em. Theo dõi các triệu chứng.</p><table><tr><th>Chỉ số</th><th>Đơn vị</th></tr>{rows}</table></article></html>'.encode()
    parsed = parse_document(raw, pipeline.artifacts.put(raw), "text/html", {}, adapter, "vi")
    chunk_list = list(chunks(parsed, "version", "parser", max_chars=100))
    table_chunks = [c for c in chunk_list if c.context_ranges]
    assert len(table_chunks) > 1
    for chunk in table_chunks:
        assert parsed.text[chunk.start_char:chunk.end_char] == chunk.text
        start, end = chunk.context_ranges[0]
        assert parsed.text[start:end] == "Chỉ số | Đơn vị"


def test_m1_at_17_single_runner_lock(lab):
    _, pipeline, _, _ = lab
    from filelock import Timeout
    with pipeline.state.runner_lock():
        with pytest.raises(Timeout):
            with pipeline.state.runner_lock():
                pass


def test_definition_container_does_not_duplicate_nested_paragraph(lab):
    _, pipeline, _, adapter = lab
    raw = ('<html><meta charset="utf-8"><h1>Bệnh và triệu chứng</h1><article><dl><dt>Triệu chứng</dt><dd><p>Bệnh có thể gây sốt ở trẻ em. Cần theo dõi các dấu hiệu bất thường và hỏi ý kiến bác sĩ.</p></dd></dl></article></html>').encode()
    parsed = parse_document(raw, pipeline.artifacts.put(raw), "text/html", {}, adapter, "vi")
    assert parsed.quality_report.gate_status == "PASS"
    assert len(parsed.blocks) == 2
    assert parsed.text.count("Bệnh có thể") == 1
    verify_locators(parsed, pipeline.artifacts)

