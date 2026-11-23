import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from medevolve.extraction import cli
from medevolve.extraction.config import ExtractionProfile, load_profile
from medevolve.extraction.contracts import validate_completed
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.grounding import document_span, evidence_for, resolve_quote
from medevolve.extraction.models import ExtractionDecision, ExtractionResult, ExtractionUnit, QuoteHint, UnitSegment
from medevolve.extraction.repository import CONSUMER, ExtractionRepository
from medevolve.extraction.schemas import export_schemas, schema_documents
from medevolve.extraction.units import build_units
from medevolve.ingestion.models import canonical, digest
from medevolve.ingestion.models import SourceAdapter
from medevolve.ingestion.parsing import chunks as ingestion_chunks, parse_document, verify_locators
from medevolve.ingestion.storage import ArtifactStore, State
from .support import completed_event, module3_stub, prepared, sample_result


def test_upgrade_v1_preserves_existing_rows(tmp_path):
    path = tmp_path / "v1.sqlite"
    db = sqlite3.connect(path)
    db.executescript(Path("medevolve/ingestion/migrations/001_initial.sql").read_text(encoding="utf-8"))
    db.execute("INSERT INTO sources(source_id,config,config_hash) VALUES('preserved','{}','original')")
    db.execute("PRAGMA user_version=1")
    db.commit()
    db.close()
    state = State(path)
    try:
        assert state.db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert state.one("SELECT config_hash FROM sources WHERE source_id='preserved'")["config_hash"] == "original"
        assert state.one("SELECT COUNT(*) AS n FROM extraction_runs")["n"] == 0
        assert state.db.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        state.close()


@pytest.mark.parametrize("language", ["vi", "zh"])
def test_m1_to_durable_intake_and_module3_contract(lab, language):
    pipeline, event, profile, verified, repository = prepared(lab, language)
    first = repository.accept_event(event, profile)
    second = repository.accept_event(event, profile)
    assert first["run_id"] == second["run_id"]
    assert first["status"] == "PLANNED"
    assert json.loads(first["profile"])["registries"]["relations"]["version"] == profile.relations.version
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM extraction_runs")["n"] == 1
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM consumer_receipts WHERE consumer=?", (CONSUMER,))["n"] == 1
    units = [ExtractionUnit.model_validate_json(row["payload"]) for row in repository.units(first["run_id"])]
    result = sample_result(verified, first, profile, units)
    copied = module3_stub(completed_event(result, pipeline.artifacts), pipeline.artifacts, verified, profile)
    assert copied.model_dump() == result.model_dump()
    assert copied.claims[0].modality == "POSSIBLE"
    assert copied.validation_status == "NOT_EVALUATED"
    assert not pipeline.state.rows("SELECT * FROM outbox_events WHERE event_type='extraction.completed'")


def test_intake_does_not_skip_another_consumers_ack(lab):
    pipeline, event, profile, _, repository = prepared(lab)
    pipeline.state.db.execute("UPDATE outbox_events SET delivery_status='ACKED' WHERE event_id=?", (event["event_id"],))
    pipeline.state.db.execute("INSERT INTO consumer_receipts VALUES('other',?,'earlier')", (event["event_id"],))
    assert len(repository.consume_once(profile)["accepted_run_ids"]) == 1
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM consumer_receipts")["n"] == 2
    assert repository.consume_once(profile)["accepted_run_ids"] == []


def test_ack_job_units_and_receipt_rollback_together(lab, monkeypatch):
    pipeline, event, profile, _, repository = prepared(lab)
    def crash(*args, **kwargs):
        raise RuntimeError("injected before transaction commit")
    monkeypatch.setattr(pipeline.state, "audit", crash)
    with pytest.raises(RuntimeError):
        repository.accept_event(event, profile)
    assert not pipeline.state.rows("SELECT * FROM extraction_runs")
    assert not pipeline.state.rows("SELECT * FROM extraction_units")
    assert not pipeline.state.rows("SELECT * FROM extraction_inbox")
    assert not pipeline.state.rows("SELECT * FROM consumer_receipts")
    assert pipeline.state.one("SELECT delivery_status FROM outbox_events WHERE event_id=?", (event["event_id"],))["delivery_status"] == "PENDING"


@pytest.mark.parametrize("failure,status", [("artifact", "BLOCKED_UPSTREAM"), ("chunks", "WAITING_INPUT"), ("policy", "REVIEW_REQUIRED"), ("mapping", "BLOCKED_UPSTREAM")])
def test_bad_input_is_durable_review_without_model(lab, monkeypatch, failure, status):
    pipeline, event, profile, verified, repository = prepared(lab)
    if failure == "artifact":
        read = pipeline.artifacts.read
        def missing(uri):
            if uri == event["normalized_text_uri"]:
                raise FileNotFoundError(uri)
            return read(uri)
        monkeypatch.setattr(pipeline.artifacts, "read", missing)
    elif failure == "chunks":
        pipeline.state.db.execute("DELETE FROM document_chunks")
    elif failure == "policy":
        source = pipeline.source(event["source_id"])
        source.policy.allow_provider = False
        pipeline.register(source)
    else:
        chunk = verified.chunks[0].model_copy(update={"start_char": -1})
        pipeline.state.db.execute("UPDATE document_chunks SET payload=? WHERE chunk_id=?", (canonical(chunk.model_dump()).decode(), chunk.chunk_id))
    run = repository.accept_event(event, profile)
    assert run["status"] == status
    assert repository.accept_event(event, profile)["run_id"] == run["run_id"]
    assert len(pipeline.state.rows("SELECT * FROM extraction_review_tasks")) == 1
    assert not pipeline.state.rows("SELECT * FROM extraction_attempts")
    assert not pipeline.state.rows("SELECT * FROM model_calls")
    assert not pipeline.state.rows("SELECT * FROM outbox_events WHERE event_type='extraction.completed'")
    if status != "REVIEW_REQUIRED":
        assert pipeline.state.rows("SELECT * FROM acquisition_review_tasks WHERE reason LIKE 'M2:%'")


def test_invalid_event_is_quarantined_without_poisoning_version(lab):
    pipeline, event, profile, _, repository = prepared(lab)
    altered = {**event, "schema_version": "1.0"}
    pipeline.state.db.execute("UPDATE outbox_events SET payload=? WHERE event_id=?", (canonical(altered).decode(), event["event_id"]))
    report = repository.consume_once(profile)
    assert report["rejected"][0]["code"] == "INPUT_EVENT_INVALID"
    assert not pipeline.state.rows("SELECT * FROM extraction_runs")
    assert not pipeline.state.rows("SELECT * FROM consumer_receipts")
    assert repository.consume_once(profile)["rejected"] == []


def test_event_id_conflict_and_variants_generations_are_distinct(lab):
    _, event, profile, _, repository = prepared(lab)
    first = repository.accept_event(event, profile)
    with pytest.raises(ExtractionError, match="EVENT_ID_CONFLICT"):
        repository.accept_event({**event, "canonical_url": "https://invalid.example"}, profile)
    direct = repository.enqueue_version(event["document_version_id"], profile, variant="EXT-B1-DIRECT")
    rerun = repository.enqueue_version(event["document_version_id"], profile, generation=1, parent_run_id=first["run_id"])
    assert len({first["run_id"], direct["run_id"], rerun["run_id"]}) == 3
    assert first["profile_hash"] != direct["profile_hash"]
    assert repository.enqueue_version(event["document_version_id"], profile, variant="EXT-B1-DIRECT")["run_id"] == direct["run_id"]


def test_roundtrip_code_points_and_repeated_quote(lab):
    _, _, _, verified, _ = prepared(lab)
    units = build_units(verified, "test_run")
    unit = next(u for u in units if "😀" in u.text)
    start, end, _ = resolve_quote(verified, unit, QuoteHint(quote="sốt"))
    assert verified.parsed.text[start:end] == "sốt"
    assert len(verified.parsed.text[:start].encode("utf-16-le")) // 2 != start
    segment = unit.segments[0]
    assert document_span(unit, unit.text.index("sốt"), unit.text.index("sốt") + 3) == (start, end)
    with pytest.raises(ExtractionError, match="SPAN_AMBIGUOUS"):
        resolve_quote(verified, unit, QuoteHint(quote="c"))
    exact = unit.text.index("sốt")
    span = evidence_for(verified, unit, QuoteHint(quote="sốt", left_context=unit.text[:exact]))
    assert span.start_char == start and span.quote_hash == digest("sốt")
    assert segment.document_start > 0


def test_overlap_ownership_is_partitioned_and_separator_is_unmapped(lab):
    _, _, _, verified, _ = prepared(lab)
    paragraph = next(c for c in verified.chunks if "😀" in c.text)
    size = len(paragraph.text)
    cut, overlap = paragraph.start_char + size * 3 // 4, paragraph.start_char + size // 2
    left = paragraph.model_copy(update={"chunk_id": "left", "end_char": cut, "text": verified.parsed.text[paragraph.start_char:cut], "text_hash": digest(verified.parsed.text[paragraph.start_char:cut])})
    right = paragraph.model_copy(update={"chunk_id": "right", "start_char": overlap, "text": verified.parsed.text[overlap:paragraph.end_char], "text_hash": digest(verified.parsed.text[overlap:paragraph.end_char])})
    chunks = sorted([c for c in verified.chunks if c.chunk_id != paragraph.chunk_id] + [left, right], key=lambda c: (c.start_char, c.end_char, c.chunk_id))
    units = build_units(replace(verified, chunks=tuple(chunks)), "overlap_run")
    source_size = sum(len(b.text) for b in verified.parsed.blocks)
    assert sum(s.document_end - s.document_start for u in units for s in u.segments if s.role == "PRIMARY") == source_size
    context_unit = next(u for u in units if u.primary_chunk_id == "right")
    assert {s.role for s in context_unit.segments} == {"PRIMARY", "CONTEXT"}
    boundary = context_unit.segments[0].unit_end
    with pytest.raises(ExtractionError, match="SPAN_CROSSES_UNMAPPED_SEGMENT"):
        document_span(context_unit, boundary - 1, boundary + 2)


@pytest.mark.parametrize("change,error", [("schema", "RESULT_CONTRACT_INVALID"), ("reference", "RESULT_CONTRACT_INVALID"), ("coverage", "RESULT_CONTRACT_INVALID"), ("surface", "MENTION_SOURCE_MISMATCH"), ("relation", "RELATION_TYPE_INVALID"), ("qualifier", "QUALIFIER_SOURCE_MISMATCH"), ("locator", "LOCATOR_UNRESOLVABLE")])
def test_consumer_rejects_invalid_or_ungrounded_exports(lab, change, error):
    pipeline, event, profile, verified, repository = prepared(lab)
    run = repository.accept_event(event, profile)
    units = build_units(verified, run["run_id"])
    result = sample_result(verified, run, profile, units)
    original_event = completed_event(result, pipeline.artifacts)
    payload = result.model_dump()
    if change == "schema":
        payload["schema_version"] = "1.0"
    elif change == "reference":
        payload["claims"][0]["subject_mention_id"] = "missing"
    elif change == "coverage":
        payload["coverage"]["passed_units"] -= 1
        payload["coverage"]["unresolved_units"] += 1
    elif change == "surface":
        payload["mentions"][0]["surface"] = "X" * len(payload["mentions"][0]["surface"])
    elif change == "relation":
        payload["claims"][0]["predicate"] = "TREATMENT_CONTEXT"
    elif change == "qualifier":
        payload["claims"][0]["qualifiers"][0]["value_text"] = "adults"
    else:
        payload["evidence_spans"][0]["raw_locators"][0]["value"] = "/different/path"
    raw = canonical(payload)
    altered_event = {**original_event, "result_uri": pipeline.artifacts.put(raw), "result_hash": digest(raw)}
    with pytest.raises(ExtractionError, match=error):
        validate_completed(altered_event, pipeline.artifacts, verified, profile)


def test_schema_export_and_action_scope_and_budget(tmp_path):
    export_schemas(tmp_path)
    assert {p.name: json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.iterdir()} == schema_documents()
    assert {name: json.loads((Path("schemas/extraction") / name).read_text(encoding="utf-8")) for name in schema_documents()} == schema_documents()
    profile = load_profile()
    with pytest.raises(ValidationError):
        ExtractionProfile.model_validate({**profile.config.model_dump(), "publish_partial_results": True})
    limits = {**profile.config.limits.model_dump(), "pilot_cost_cap_usd": 5}
    with pytest.raises(ValidationError):
        ExtractionProfile.model_validate({**profile.config.model_dump(), "limits": limits})
    decision = {"extraction_run_id": "r", "decision_id": "d", "plan_revision": 1, "observation_ids": ["o"], "action": "GET_CONTEXT", "arguments": {"unit_id": "u", "context_kind": "PREVIOUS_PARAGRAPH", "block_ids": ["b"]}, "reason_code": "ANTECEDENT_MISSING", "decision_summary": "Read source", "expected_postcondition": "Resolve or review"}
    assert ExtractionDecision.model_validate(decision).arguments.block_ids == ["b"]
    with pytest.raises(ValidationError):
        ExtractionDecision.model_validate({**decision, "action": "FINALIZE_RUN"})
    with pytest.raises(ValidationError):
        ExtractionDecision.model_validate({**decision, "arguments": {**decision["arguments"], "url": "https://external.example"}})


def test_cli_schemas_needs_no_database_or_key(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert cli.main(["--config", "does-not-exist.yaml", "schemas", "--output", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["model_called"] is False


def test_waiting_input_resumes_same_job_after_chunks_arrive(lab):
    pipeline, event, profile, _, repository = prepared(lab)
    chunks = pipeline.state.rows("SELECT * FROM document_chunks")
    pipeline.state.db.execute("DELETE FROM document_chunks")
    waiting = repository.accept_event(event, profile)
    assert waiting["status"] == "WAITING_INPUT"
    for chunk in chunks:
        pipeline.state.db.execute("INSERT INTO document_chunks(chunk_id,document_version_id,start_char,end_char,text_hash,payload) VALUES(?,?,?,?,?,?)", tuple(chunk[k] for k in ("chunk_id", "document_version_id", "start_char", "end_char", "text_hash", "payload")))
    planned = repository.accept_event(event, profile)
    assert planned["status"] == "PLANNED"
    assert planned["run_id"] == waiting["run_id"]
    assert planned["deadline"] == waiting["deadline"]
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM extraction_runs")["n"] == 1
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM consumer_receipts")["n"] == 1
    assert pipeline.state.one("SELECT status FROM extraction_review_tasks")["status"] == "RESOLVED"


@pytest.mark.parametrize("fixture,language", [("vi/text.html", "vi"), ("zh/text.html", "zh"), ("zh/table.html", "zh")])
def test_authored_fixtures_preserve_m1_locators_and_expected_source(fixture, language, tmp_path):
    root = Path("tests/extraction/fixtures")
    raw = (root / fixture).read_bytes()
    artifacts = ArtifactStore(tmp_path / "artifacts")
    adapter = SourceAdapter(source_id="synthetic", quality_profile_approved=True, min_body_chars=30)
    parsed = parse_document(raw, artifacts.put(raw), "text/html", {}, adapter, language)
    assert parsed.quality_report.gate_status == "PASS"
    verify_locators(parsed, artifacts)
    expected = json.loads((root / "expected.json").read_text(encoding="utf-8"))[fixture]
    for claim in expected["claims"]:
        assert claim["subject"] in parsed.text
        assert claim["object"] in parsed.text
    for quote in expected.get("required_context", []):
        assert quote in parsed.text
    assert all(parsed.text[c.start_char:c.end_char] == c.text for c in ingestion_chunks(parsed, "dv_synthetic", "synthetic-parser"))


def test_database_blocks_cross_run_references_and_mutating_result(lab):
    pipeline, event, profile, _, repository = prepared(lab)
    first = repository.accept_event(event, profile)
    second = repository.enqueue_version(event["document_version_id"], profile, variant="EXT-B1-DIRECT")
    pipeline.state.db.execute("INSERT INTO mentions(mention_id,run_id,occurrence_key,payload) VALUES('m',?,'key','{}')", (first["run_id"],))
    with pytest.raises(sqlite3.IntegrityError):
        pipeline.state.db.execute("INSERT INTO claim_candidates(claim_candidate_id,run_id,subject_id,object_id,normalized_claim_hash,payload) VALUES('c',?,'m','m','hash','{}')", (second["run_id"],))
    pipeline.state.db.execute("INSERT INTO extraction_results(run_id,result_hash,result_uri,schema_version,coverage,gate_report,committed_at) VALUES(?,'hash','uri','2.0','{}','{}','now')", (first["run_id"],))
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_EXTRACTION_RESULT"):
        pipeline.state.db.execute("UPDATE extraction_results SET result_hash='new'")
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_EXTRACTION_RESULT"):
        pipeline.state.db.execute("DELETE FROM extraction_results")
    pipeline.state.db.execute("INSERT INTO mentions(mention_id,run_id,occurrence_key,payload) VALUES('late',?,'new-key','{}')", (second["run_id"],))
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_EXTRACTION_RECORD"):
        pipeline.state.db.execute("UPDATE mentions SET run_id=? WHERE mention_id='late'", (first["run_id"],))


def test_cli_verification_is_read_only_then_intake_and_status(lab, tmp_path, capsys, monkeypatch):
    pipeline, event, _, _, _ = prepared(lab)
    config_path = tmp_path / "shared.yaml"
    config_path.write_text(yaml.safe_dump(pipeline.experiment.model_dump()), encoding="utf-8")
    def no_paid_call(*args, **kwargs):
        pytest.fail("Foundation commands must not call a model")
    monkeypatch.setattr("httpx.Client.post", no_paid_call)
    options = ["--config", str(config_path)]
    assert cli.main(options + ["verify-input", "--document-version", event["document_version_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["input_valid"]
    assert not pipeline.state.rows("SELECT * FROM consumer_receipts")
    assert cli.main(options + ["intake", "--limit", "1"]) == 0
    run_id = json.loads(capsys.readouterr().out)["accepted_run_ids"][0]
    assert cli.main(options + ["status", run_id]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["status"] == "PLANNED" and status["units"] > 0
