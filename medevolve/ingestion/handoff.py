"""Read-only validation of the Module 1 → Module 2 contract."""
import json

from .models import AcquisitionManifest, DocumentChunk, DocumentRevisionEvent, DocumentSourceRemoved, DocumentVersionCreated, ParsedDocument, digest
from .network import AcquisitionError
from .parsing import content_hash, verify_locators


def validate_event(state, artifacts, event):
    kind = event["event_type"]
    if kind == "document.source_removed":
        DocumentSourceRemoved.model_validate(event)
        return 0
    if kind in {"document.version.superseded", "document.current_version.changed"}:
        DocumentRevisionEvent.model_validate(event)
        return 0
    if kind != "document.version.created":
        raise AcquisitionError("UNSUPPORTED_HANDOFF_EVENT")
    created = DocumentVersionCreated.model_validate(event)
    stored = state.one("SELECT dv.document_id,dv.content_hash,d.source_id,d.canonical_url FROM document_versions dv JOIN documents d ON d.document_id=dv.document_id WHERE dv.document_version_id=?", (created.document_version_id,))
    if not stored or any(stored[key] != getattr(created, key) for key in ("document_id", "source_id", "canonical_url", "content_hash")):
        raise AcquisitionError("VERSION_IDENTITY_MISMATCH")
    manifest = AcquisitionManifest.model_validate(artifacts.load(created.acquisition_manifest_uri))
    if manifest.document_version_id != created.document_version_id or manifest.quality_report.gate_status != "PASS":
        raise AcquisitionError("INVALID_HANDOFF")
    for key in ("source_id", "content_hash", "parser_version", "raw_object_uri", "normalized_text_uri", "parsed_blocks_uri"):
        if getattr(created, key) != getattr(manifest, key):
            raise AcquisitionError("MANIFEST_EVENT_MISMATCH")
    text = artifacts.read(created.normalized_text_uri).decode("utf-8")
    if digest(text) != manifest.text_hash or digest(artifacts.read(created.raw_object_uri)) != manifest.raw_hash:
        raise AcquisitionError("HASH_MISMATCH")
    parsed = ParsedDocument.model_validate(artifacts.load(created.parsed_blocks_uri))
    if parsed.text != text or parsed.quality_report.gate_status != "PASS":
        raise AcquisitionError("INVALID_HANDOFF")
    if content_hash(parsed) != created.content_hash:
        raise AcquisitionError("CONTENT_HASH_MISMATCH")
    verify_locators(parsed, artifacts)
    for uri in manifest.component_artifacts:
        artifacts.read(uri)
    rows = state.rows("SELECT payload FROM document_chunks WHERE document_version_id=?", (created.document_version_id,))
    if not rows:
        raise AcquisitionError("CHUNKS_MISSING")
    for row in rows:
        chunk = DocumentChunk.model_validate_json(row["payload"])
        if chunk.document_version_id != created.document_version_id or text[chunk.start_char:chunk.end_char] != chunk.text or digest(chunk.text) != chunk.text_hash:
            raise AcquisitionError("OFFSET_MISMATCH")
    return len(rows)


def verify_run(pipeline, run_id):
    pipeline.run(run_id)
    rows = pipeline.state.rows("SELECT DISTINCT dv.payload FROM document_versions dv JOIN document_observations o ON o.document_version_id=dv.document_version_id JOIN source_fetches f ON f.fetch_id=o.fetch_id WHERE f.run_id=?", (run_id,))
    chunks = sum(validate_event(pipeline.state, pipeline.artifacts, json.loads(row["payload"])) for row in rows)
    return {"run_id": run_id, "documents": len(rows), "chunks": chunks, "handoff_valid": True, "database_modified": False}
