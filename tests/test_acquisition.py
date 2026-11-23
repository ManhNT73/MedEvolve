import json
import unicodedata
from datetime import datetime, timedelta

import httpx
import pytest

from tests.support.consumers import consume_outbox
from medevolve.ingestion.discovery import Discovery
from tests.support.environment import article, expected
from medevolve.ingestion.network import AcquisitionError, Budget, Fetcher, PolicyGuard, normalize_url
from medevolve.ingestion.parsing import chunks, parse_document, verify_locators
from medevolve.ingestion.reporting import replay
from medevolve.ingestion.storage import ArtifactStore, State


def test_m1_at_01_scope_policy_dns_and_disabled(lab):
    env, pipeline, source, adapter = lab
    guard = PolicyGuard(source)
    with pytest.raises(AcquisitionError, match="PRIVATE_ADDRESS_DENIED"):
        guard.check("http://127.0.0.1/vi/article")
    with pytest.raises(AcquisitionError, match="OUT_OF_SCOPE"):
        guard.check("https://unapproved.example/article")
    source.policy.enabled = False
    pipeline.register(source)
    with pytest.raises(AcquisitionError, match="SOURCE_ONBOARDING_REQUIRED"):
        pipeline.create_run(source.source_id)


def test_m1_at_02_onboarding_requires_independent_gold(lab):
    env, pipeline, source, adapter = lab
    adapter.template_id, adapter.version = "unknown", "unknown-v1"
    candidate = pipeline.propose(source.source_id, adapter)
    with pytest.raises(AcquisitionError, match="INDEPENDENT_GOLD_REQUIRED"):
        pipeline.test_adapter(candidate, source.source_id + "__unknown")
    with pytest.raises(AcquisitionError, match="RELEASE_GATE_FAILED"):
        pipeline.activate(candidate, "made-up", None)


def test_m1_at_03_refresh_even_without_new_feed(lab):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    assert pipeline.baseline(run)["status"] == "COMPLETED_SCOPE"
    env.revision = 2
    pipeline.state.db.execute("UPDATE url_frontier SET next_fetch_at='2000-01-01T00:00:00+00:00'")
    refresh = pipeline.create_run(source.source_id, mode="refresh")
    assert pipeline.checkpoint(refresh)["obligations"] == []
    assert pipeline.baseline(refresh)["status"] == "COMPLETED_SCOPE"
    assert len(pipeline.state.rows("SELECT * FROM document_versions")) == 2


@pytest.mark.parametrize("channel,path", [("rss", "/feed/vi"), ("sitemap", "/sitemap.xml"), ("api", "/api/list"), ("html_listing", "/vi/")])
def test_m1_at_04_discovery_channels(lab, channel, path):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    try:
        result = Discovery(pipeline.state, pipeline.artifacts, fetcher, source, adapter).discover(channel, env.base + path)
    finally:
        fetcher.close()
    assert result["complete"]
    rows = pipeline.state.rows("SELECT * FROM url_frontier")
    assert len(rows) == 1
    assert rows[0]["normalized_url"] == env.base + "/vi/article"
    assert not pipeline.state.rows("SELECT * FROM document_versions")


def test_m1_at_05_normalization_and_checkpoint(lab):
    env, pipeline, source, adapter = lab
    assert normalize_url("https://EXAMPLE.org/A?utm_source=x&id=2&lang=zh#x", ["utm_source"]) == "https://example.org/A?id=2&lang=zh"
    assert normalize_url("https://example.org/A?id=1") != normalize_url("https://example.org/a?id=1")
    for path in ["/a/%2e%2e/admin", "/a/../admin", "/a%2fb"]:
        with pytest.raises(AcquisitionError):
            normalize_url("https://example.org" + path)
    adapter.max_pagination_pages = 1
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    try:
        result = Discovery(pipeline.state, pipeline.artifacts, fetcher, source, adapter).discover("html_listing", env.base + "/vi/")
        assert not result["complete"] and result["pending"]
        saved = pipeline.checkpoint(run)["discovery"]["html_listing:" + env.base + "/vi/"]
        adapter.max_pagination_pages = 10
        resumed = Discovery(pipeline.state, pipeline.artifacts, fetcher, source, adapter).discover("html_listing", env.base + "/vi/", saved)
        assert resumed["complete"]
    finally:
        fetcher.close()


def test_m1_at_06_cache_retry_access_and_redirect(lab):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    try:
        first = fetcher.fetch(env.base + "/vi/article")
        second = fetcher.fetch(env.base + "/vi/article")
        assert first["status"] == 200 and second["status"] == 304
        assert first["raw_uri"] == second["raw_uri"]
        assert fetcher.fetch(env.base + "/blocked")["result_code"] == "ACCESS_BLOCKED"
        with pytest.raises(AcquisitionError, match="OUT_OF_SCOPE"):
            fetcher.fetch(env.base + "/redirect-private")
        with pytest.raises(AcquisitionError, match="RETRY_WAIT"):
            fetcher.fetch(env.base + "/retry")
        with pytest.raises(AcquisitionError, match="ROBOTS_DENIED"):
            fetcher.fetch(env.base + "/denied")
        assert "/denied" not in env.requests
    finally:
        fetcher.close()


def test_m1_at_06_304_without_baseline_retries(lab):
    env, pipeline, source, adapter = lab
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(304 if len(calls) == 1 else 200, content=article().encode(), headers={"content-type": "text/html; charset=utf-8"})
    source.policy.respect_robots = False
    pipeline.register(source)
    run = pipeline.create_run(source.source_id)
    fetcher = Fetcher(pipeline.state, pipeline.artifacts, source, run, client=httpx.Client(transport=httpx.MockTransport(handler)), guard=PolicyGuard(source, test_hosts={"127.0.0.1"}))
    assert fetcher.fetch(env.base + "/vi/article")["status"] == 200
    assert len(calls) == 2
    fetcher.close()


def test_m1_at_07_js_shell_is_not_full_text(lab):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    try:
        fetch = fetcher.fetch(env.base + "/shell")
        assert pipeline.process_fetch(run, fetch, adapter) != "VERSION_CREATED"
        assert not pipeline.state.rows("SELECT * FROM document_versions")
    finally:
        fetcher.close()


@pytest.mark.parametrize("mime,raw,kwargs", [
    ("application/json", json.dumps({"title": "Bệnh", "body": "Bệnh có thể gây sốt. " * 10}, ensure_ascii=False).encode(), {}),
    ("application/xml", ('<?xml version="1.0" encoding="UTF-8"?><doc><title>Bệnh</title><body>' + "Bệnh có thể gây sốt. " * 10 + '</body></doc>').encode(), {}),
])
def test_m1_at_08_structured_formats(lab, mime, raw, kwargs):
    env, pipeline, source, adapter = lab
    uri = pipeline.artifacts.put(raw)
    parsed = parse_document(raw, uri, mime, {}, adapter, "vi")
    assert parsed.quality_report.gate_status == "PASS"
    verify_locators(parsed, pipeline.artifacts)


def test_m1_at_08_xml_external_entities_denied(lab):
    _, pipeline, _, adapter = lab
    raw = b'<?xml version="1.0"?><!DOCTYPE doc [<!ENTITY xxe SYSTEM "file:///C:/Windows/win.ini">]><doc><body>&xxe;</body></doc>'
    with pytest.raises(AcquisitionError, match="XML_DTD_DENIED"):
        parse_document(raw, pipeline.artifacts.put(raw), "application/xml", {}, adapter, "vi")


@pytest.mark.parametrize("language", ["vi", "zh"])
def test_m1_at_09_unicode_table_and_offsets(lab, language):
    _, pipeline, _, adapter = lab
    raw = unicodedata.normalize("NFD", article(language)).encode("utf-8")
    uri = pipeline.artifacts.put(raw)
    parsed = parse_document(raw, uri, "text/html", {"content-type": "text/html; charset=utf-8"}, adapter, language)
    assert parsed.text == "\n\n".join(expected(language))
    assert parsed.quality_report.gate_status == "PASS"
    verify_locators(parsed, pipeline.artifacts)
    for chunk in chunks(parsed, "version", "parser"):
        assert parsed.text[chunk.start_char:chunk.end_char] == chunk.text
    assert "µg/mL" in parsed.text and "≥" in parsed.text


def test_m1_at_10_quality_regression_blocks_handoff(lab):
    _, pipeline, _, adapter = lab
    raw = '<html><h1>Bệnh</h1><article><p>Sốt</p></article></html>'.encode()
    parsed = parse_document(raw, pipeline.artifacts.put(raw), "text/html", {"content-type": "text/html; charset=utf-8"}, adapter, "vi", "x" * 500)
    assert parsed.quality_report.gate_status != "PASS"
    assert "PARSE_REGRESSION_SUSPECTED" in parsed.quality_report.reasons


def test_m1_at_11_version_banner_revision_revert_parser(lab):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    def acquire():
        return pipeline.process_fetch(run, fetcher.fetch(env.base + "/vi/article", conditional=False), adapter)
    assert acquire() == "VERSION_CREATED"
    env.banner = "B"
    assert acquire() == "UNCHANGED"
    env.revision = 2
    assert acquire() == "VERSION_CREATED"
    env.revision = 1
    assert acquire() == "SOURCE_REVERT"
    assert len(pipeline.state.rows("SELECT * FROM document_versions")) == 2
    adapter.body_selector = "body article"
    assert acquire() == "VERSION_CREATED"
    superseded = [json.loads(r["payload"]) for r in pipeline.state.rows("SELECT payload FROM outbox_events WHERE event_type='document.version.superseded'")]
    assert {e["change_reason"] for e in superseded} == {"SOURCE_CHANGE", "PARSER_REPROCESS"}
    fetcher.close()


def test_m1_at_11_removal_requires_spaced_confirmations(lab):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    good = fetcher.fetch(env.base + "/vi/article")
    pipeline.process_fetch(run, good, adapter)
    document = pipeline.state.one("SELECT * FROM documents")
    missing = fetcher.fetch(env.base + "/missing")
    assert pipeline.removal(source, missing, document) == "REMOVAL_SUSPECTED"
    missing2 = fetcher.fetch(env.base + "/missing")
    missing2["fetched_at"] = (datetime.fromisoformat(missing["fetched_at"]) + timedelta(days=1, seconds=1)).isoformat()
    assert pipeline.removal(source, missing2, document) == "SOURCE_REMOVED"
    assert len(pipeline.state.rows("SELECT * FROM outbox_events WHERE event_type='document.source_removed'")) == 1
    assert pipeline.state.rows("SELECT * FROM document_versions")
    fetcher.close()


def test_m1_at_12_consumer_idempotency_and_artifact_integrity(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    pipeline.baseline(run)
    assert consume_outbox(pipeline.state, pipeline.artifacts)["extraction"] == 1
    assert consume_outbox(pipeline.state, pipeline.artifacts)["extraction"] == 0
    event = json.loads(pipeline.state.one("SELECT payload FROM outbox_events WHERE event_type='document.version.created'")["payload"])
    uri = event["normalized_text_uri"]
    key = uri.rsplit("/", 1)[-1]
    (pipeline.artifacts.root / key[:2] / key).write_bytes(b"corruption")
    with pytest.raises(ValueError, match="ARTIFACT_CORRUPTED"):
        consume_outbox(pipeline.state, pipeline.artifacts)


def test_m1_at_14_adapter_release_gate_and_stale_version(lab):
    env, pipeline, source, adapter = lab
    active = pipeline.state.one("SELECT active_adapter_id FROM sources")["active_adapter_id"]
    adapter.version, adapter.body_selector = "bad-patch", "h1"
    candidate = pipeline.propose(source.source_id, adapter, active)
    report = pipeline.test_adapter(candidate, source.source_id + "__article")
    assert not report["passed"]
    with pytest.raises(AcquisitionError, match="RELEASE_GATE_FAILED"):
        pipeline.activate(candidate, report["report_id"], active)
    adapter.version, adapter.body_selector = "good-patch", "body article"
    candidate = pipeline.propose(source.source_id, adapter, active)
    report = pipeline.test_adapter(candidate, source.source_id + "__article")
    assert report["passed"]
    with pytest.raises(AcquisitionError, match="STALE_ADAPTER_VERSION"):
        pipeline.activate(candidate, report["report_id"], "old")
    pipeline.activate(candidate, report["report_id"], active, "acquisition_controller")


def test_m1_at_15_action_policy_and_replay(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    decision = pipeline.make_decision(run, {"action": "INSPECT_SOURCE", "url": "https://evil.example/"})
    first = pipeline.execute(decision)
    assert first.result_code == "UNOBSERVED_URL"
    assert pipeline.execute(decision) == first
    assert len(pipeline.state.rows("SELECT * FROM acquisition_actions")) == 1
    false_stop = pipeline.execute(pipeline.make_decision(run, {"action": "STOP_RUN", "status": "COMPLETED_SCOPE"}))
    assert false_stop.result_code == "FALSE_COMPLETION"
    patch = pipeline.make_decision(run, {"action": "PROPOSE_ADAPTER", "base_version": None, "patch": {"quality_profile_approved": True}})
    assert pipeline.execute(patch).result_code == "POLICY_DENIED"


def test_discovered_feed_url_is_valid_inspection_evidence(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    url = env.base + "/vi/article"
    assert pipeline.execute(pipeline.make_decision(run, {"action": "INSPECT_SOURCE", "url": url})).result_code == "UNOBSERVED_URL"
    discovery = pipeline.execute(pipeline.make_decision(run, {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"}))
    assert discovery.result_code == "OK"
    assert url not in pipeline.checkpoint(run)["observed_urls"]
    inspected = pipeline.execute(pipeline.make_decision(run, {"action": "INSPECT_SOURCE", "url": url}))
    assert inspected.result_code == "OK"
    assert inspected.artifact_refs
    batch = pipeline.execute(pipeline.make_decision(run, {"action": "RUN_BATCH", "max_documents": 10}))
    assert batch.measured_changes["accepted"] == 1


def test_frontier_evidence_does_not_cross_source_scope(lab):
    env, pipeline, vi, _ = lab
    zh, _ = env.setup(pipeline, language="zh")
    zh_run = pipeline.create_run(zh.source_id)
    assert pipeline.execute(pipeline.make_decision(zh_run, {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/zh"})).result_code == "OK"
    vi_run = pipeline.create_run(vi.source_id)
    result = pipeline.execute(pipeline.make_decision(vi_run, {"action": "INSPECT_SOURCE", "url": env.base + "/zh/article"}))
    assert result.result_code == "UNOBSERVED_URL"


def test_observed_frontier_does_not_override_fetch_policy(lab):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    pipeline.execute(pipeline.make_decision(run, {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"}))
    # Even if an out-of-scope reference exists in persisted evidence, the request
    # boundary must reject it before network I/O.
    url = "https://evil.example/article"
    pipeline.state.db.execute("UPDATE url_frontier SET normalized_url=? WHERE source_id=?", (url, source.source_id))
    before = Budget(pipeline.state, run).snapshot()
    result = pipeline.execute(pipeline.make_decision(run, {"action": "INSPECT_SOURCE", "url": url}))
    assert result.result_code == "OUT_OF_SCOPE"
    assert Budget(pipeline.state, run).snapshot() == before


def test_m1_at_16_17_budget_survives_reopen(lab):
    _, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    Budget(pipeline.state, run).reserve(requests=100)
    pipeline.state.close()
    pipeline.state = State(pipeline.experiment.state_db)
    with pytest.raises(AcquisitionError, match="BUDGET_EXHAUSTED"):
        Budget(pipeline.state, run).reserve(requests=1)
    assert Budget(pipeline.state, run).snapshot()["requests"] == 100


def test_m1_at_17_crash_after_version_commit(lab, monkeypatch):
    env, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    discovery = pipeline.make_decision(run, {"action": "DISCOVER_URLS", "channel": "rss", "endpoint": env.base + "/feed/vi"})
    pipeline.execute(discovery)
    decision = pipeline.make_decision(run, {"action": "RUN_BATCH", "max_documents": 10}, identity="crash-batch")
    real = pipeline.process_fetch
    crashed = []
    def interrupt(*args, **kwargs):
        result = real(*args, **kwargs)
        if not crashed:
            crashed.append(True)
            raise KeyboardInterrupt("injected process termination after commit")
        return result
    monkeypatch.setattr(pipeline, "process_fetch", interrupt)
    with pytest.raises(KeyboardInterrupt):
        pipeline.execute(decision)
    before = Budget(pipeline.state, run).snapshot()["requests"]
    monkeypatch.setattr(pipeline, "process_fetch", real)
    observation = pipeline.execute(decision)
    assert observation.result_code == "OK"
    assert Budget(pipeline.state, run).snapshot()["requests"] == before
    assert len(pipeline.state.rows("SELECT * FROM document_versions")) == 1
    assert len(pipeline.state.rows("SELECT * FROM outbox_events WHERE event_type='document.version.created'")) == 1


def test_m1_at_18_replay_and_export(lab, tmp_path):
    _, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    pipeline.baseline(run)
    result = replay(pipeline, run)
    assert result["complete"] and not result["model_called"]
    from medevolve.ingestion.reporting import export_run
    report = export_run(pipeline, run, tmp_path / "export")
    assert report["status"] == "COMPLETED_SCOPE"
    assert json.loads((tmp_path / "export/events.json").read_text(encoding="utf-8"))


def test_artifact_uri_escape_denied(tmp_path):
    store = ArtifactStore(tmp_path)
    for uri in ["file:///etc/passwd", "artifact://sha256/../../secrets", "https://example.org"]:
        with pytest.raises(ValueError, match="ARTIFACT_URI_DENIED"):
            store.read(uri)


def test_m1_at_17_failure_inside_outbox_transaction_rolls_back(lab, monkeypatch):
    env, pipeline, source, adapter = lab
    run = pipeline.create_run(source.source_id)
    fetcher = pipeline.fetcher(run)
    fetch = fetcher.fetch(env.base + "/vi/article")
    real = pipeline.state.event
    def crash(*args, **kwargs):
        raise KeyboardInterrupt("injected crash before outbox insert")
    monkeypatch.setattr(pipeline.state, "event", crash)
    with pytest.raises(KeyboardInterrupt):
        pipeline.process_fetch(run, fetch, adapter)
    assert not pipeline.state.rows("SELECT * FROM document_versions")
    assert not pipeline.state.rows("SELECT * FROM outbox_events")
    monkeypatch.setattr(pipeline.state, "event", real)
    assert pipeline.process_fetch(run, fetch, adapter) == "VERSION_CREATED"
    assert consume_outbox(pipeline.state, pipeline.artifacts)["extraction"] == 1
    fetcher.close()


def test_run_configuration_is_frozen(lab):
    _, pipeline, source, _ = lab
    run = pipeline.create_run(source.source_id)
    pipeline.experiment.limits.max_tokens += 1
    with pytest.raises(AcquisitionError, match="EXPERIMENT_CONFIG_CHANGED"):
        pipeline.locked_source(run)
