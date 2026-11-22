import json

import pytest

from medevolve.ingestion.handoff import verify_run
from medevolve.ingestion.models import DocumentChunk, DocumentVersionCreated
from medevolve.ingestion.reporting import export_run, replay
from medevolve.ingestion.storage import State


@pytest.mark.parametrize("language", ["vi", "zh"])
def test_verify_replay_export_never_ack_module2_events(lab, tmp_path, language):
    env, pipeline, source, _ = lab
    if language == "zh":
        source, _ = env.setup(pipeline, language)
    run = pipeline.create_run(source.source_id)
    pipeline.baseline(run)
    report = verify_run(pipeline, run)
    assert report["handoff_valid"] and report["documents"] == 1
    assert report["chunks"] > 0
    assert replay(pipeline, run)["complete"]
    export_run(pipeline, run, tmp_path)
    events = json.loads((tmp_path / "events.json").read_text(encoding="utf-8"))
    created = [DocumentVersionCreated.model_validate(e) for e in events if e["event_type"] == "document.version.created"]
    assert len(created) == 1
    chunks = json.loads((tmp_path / "chunks.json").read_text(encoding="utf-8"))
    assert all(DocumentChunk.model_validate(c).document_version_id == created[0].document_version_id for c in chunks)
    manifest = json.loads((tmp_path / "handoff.json").read_text(encoding="utf-8"))
    assert manifest["artifact_root"] == str(pipeline.artifacts.root)
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM consumer_receipts")["n"] == 0
    assert pipeline.state.one("SELECT delivery_status FROM outbox_events WHERE event_type='document.version.created'")["delivery_status"] == "PENDING"


def test_read_only_state_refuses_updates(lab):
    import sqlite3
    _, pipeline, _, _ = lab
    state = State(pipeline.experiment.state_db, read_only=True)
    try:
        with state.transaction():
            assert state.one("SELECT COUNT(*) AS n FROM sources")["n"] == 1
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                state.db.execute("DELETE FROM sources")
    finally:
        state.close()
