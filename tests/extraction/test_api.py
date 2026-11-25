import json
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from medevolve.extraction.api import make_server
from medevolve.extraction.runtime import BaselineRuntime
from .provider_double import ProviderDouble, prose_input


@contextmanager
def api_client(pipeline, profile):
    server = make_server(pipeline.experiment, profile, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
        try:
            yield client
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


def test_api_idempotency_source_result_and_origin_scope(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    with api_client(pipeline, profile) as client:
        endpoint = f'/v1/document-versions/{run["document_version_id"]}/extract'
        headers = {"X-MedEvolve-Local": "1", "Idempotency-Key": "same-request"}
        body = {"profile_id": profile.config.profile_id, "variant": "EXT-B1-DIRECT"}
        first = client.post(endpoint, headers=headers, json=body)
        assert first.status_code == 202, first.text
        assert client.post(endpoint, headers=headers, json=body).json() == first.json()
        assert client.post(endpoint, headers=headers, json={**body, "variant": "EXT-FULL"}).status_code == 409
        assert client.post(endpoint, headers={**headers, "Origin": "https://untrusted.example"}, json=body).status_code == 403
        assert client.get('/v1/extraction-runs/'+run["run_id"]+'/result').status_code == 202
        source = client.get('/v1/extraction-runs/'+run["run_id"]+'/source').json()
        assert "😀" in source["text"]
        provider = ProviderDouble(profile)
        assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "COMPLETED"
        result = client.get('/v1/extraction-runs/'+run["run_id"]+'/result').json()
        evidence = result["evidence_spans"][0]
        assert client.get('/v1/evidence-spans/'+evidence["evidence_id"]).json()["quote"] == evidence["quote"]
        assert client.get('/').status_code == 200
        assert client.get('/v1/artifacts/'+('0'*64)+'?run_id='+run["run_id"]).status_code == 403


def test_review_correction_is_revision_checked_and_published_without_a_model_call(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile, mode="unsupported")
    assert BaselineRuntime(repository, profile, provider.backend).run(run["run_id"])["status"] == "REVIEW_REQUIRED"
    task_id = pipeline.state.one("SELECT task_id FROM extraction_review_tasks WHERE run_id=?", (run["run_id"],))["task_id"]
    with api_client(pipeline, profile) as client:
        task = client.get('/v1/extraction-review-tasks/'+task_id).json()
        body = {"expected_revision": task["revision"], "reviewed_artifact_hash": task["reviewed_artifact_hash"], "decision": "CORRECT_EXTRACTION", "reason": "Rechecked source and preserved population", "draft": task["draft"]}
        headers = {"X-MedEvolve-Local": "1"}
        bad = {**body, "draft": {**task["draft"], "mentions": [{**task["draft"]["mentions"][0], "source": {**task["draft"]["mentions"][0]["source"], "quote": "không có trong nguồn"}}, *task["draft"]["mentions"][1:]]}}
        refused = client.post('/v1/extraction-review-tasks/'+task_id+'/decision', headers=headers, json=bad)
        assert refused.status_code == 422 and refused.json()["error"] == "REVIEW_DRAFT_INVALID" and refused.json()["details"]["code"]
        calls = len(provider.posts)
        decided = client.post('/v1/extraction-review-tasks/'+task_id+'/decision', headers=headers, json=body)
        assert decided.status_code == 200 and decided.json()["run_status"] == "COMPLETED"
        assert client.post('/v1/extraction-review-tasks/'+task_id+'/decision', headers=headers, json=body).status_code == 409
    # The correction is the decision for its unit: committed without asking the model again.
    assert len(provider.posts) == calls and pipeline.state.rows("SELECT * FROM extraction_results")
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM extraction_attempts WHERE run_id=? AND kind='REVIEW'", (run["run_id"],))["n"] == 1


def test_viewer_uses_code_point_highlights_and_escapes_source(lab, monkeypatch):
    from playwright.sync_api import sync_playwright
    root = Path('data/browsers').resolve()
    if root.is_dir():
        monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(root))
    pipeline, _, profile, _ = prose_input(lab, monkeypatch)
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip('Install Chromium for viewer integration')
        with api_client(pipeline, profile) as client:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width":1280,"height":800})
            page.goto(str(client.base_url))
            page.wait_for_function('typeof window.renderSource === "function"')
            page.evaluate('renderSource("😀 Bệnh A <img src=x onerror=alert(1)>", [{start_char:2,end_char:8}])')
            assert page.locator('#source mark').inner_text() == 'Bệnh A'
            assert page.locator('#source img').count() == 0
            assert page.evaluate('codePointToUtf16("😀 Bệnh",2)') == 3
            page.set_viewport_size({"width":390,"height":844})
            page.evaluate('document.getElementById("sourceMeta").textContent="source_"+"a".repeat(200)')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            browser.close()
