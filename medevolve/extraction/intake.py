"""Read-only input verification. Only the repository may acknowledge delivery."""
from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic import ValidationError

from medevolve.ingestion.handoff import validate_event
from medevolve.ingestion.models import AcquisitionManifest, DocumentChunk, DocumentVersionCreated, ParsedDocument, Source, digest
from medevolve.ingestion.network import AcquisitionError
from .errors import ExtractionError


@dataclass(frozen=True)
class VerifiedInput:
    event: DocumentVersionCreated
    manifest: AcquisitionManifest
    parsed: ParsedDocument
    chunks: tuple[DocumentChunk, ...]
    source_policy_hash: str
    _artifacts: object

    @property
    def manifest_hash(self):
        return digest(self.manifest.model_dump())

    @property
    def chunk_manifest_hash(self):
        return digest([c.model_dump() for c in self.chunks])


def read_chunks(state, version_id):
    rows = state.rows("SELECT * FROM document_chunks WHERE document_version_id=? ORDER BY start_char,end_char,chunk_id", (version_id,))
    chunks = []
    for row in rows:
        chunk = DocumentChunk.model_validate_json(row["payload"])
        if any(row[field] != getattr(chunk, field) for field in ("chunk_id", "document_version_id", "start_char", "end_char", "text_hash")):
            raise ExtractionError("INPUT_MAPPING_INVALID")
        chunks.append(chunk)
    return tuple(chunks)


def covers(ranges, start, end):
    cursor = start
    for left, right in sorted(ranges):
        if left > cursor:
            break
        cursor = max(cursor, right)
        if cursor >= end:
            return True
    return False


def verify_input(state, artifacts, event, profile, *, require_provider=True) -> VerifiedInput:
    try:
        created = DocumentVersionCreated.model_validate(event)
        source_row = state.one("SELECT config,config_hash FROM sources WHERE source_id=?", (created.source_id,))
        if source_row is None:
            raise ExtractionError("INPUT_SOURCE_MISSING")
        source = Source.model_validate_json(source_row["config"])
        if source_row["config_hash"] != digest(source.model_dump()):
            raise ExtractionError("INPUT_SOURCE_CONFIG_INVALID")
        policy = source.policy
        if not (policy.approved and policy.allow_store and policy.license_policy) or (require_provider and not (policy.enabled and policy.allow_provider)):
            raise ExtractionError("PROFILE_ROUTE_DENIED")
        if created.language not in profile.config.supported_languages:
            raise ExtractionError("LANGUAGE_UNSUPPORTED")
        validate_event(state, artifacts, created.model_dump())
        manifest = AcquisitionManifest.model_validate(artifacts.load(created.acquisition_manifest_uri))
        parsed = ParsedDocument.model_validate(artifacts.load(created.parsed_blocks_uri))
        chunks = read_chunks(state, created.document_version_id)
        version = state.one("SELECT parser_version,text_hash,manifest_uri FROM document_versions WHERE document_version_id=?", (created.document_version_id,))
        if version["parser_version"] != created.parser_version or version["text_hash"] != manifest.text_hash or version["manifest_uri"] != created.acquisition_manifest_uri:
            raise ExtractionError("INPUT_VERSION_IDENTITY_MISMATCH")
        if parsed.language != created.language:
            raise ExtractionError("INPUT_LANGUAGE_MISMATCH")
        allowed_artifacts = {manifest.raw_object_uri, *manifest.component_artifacts}
        blocks = {b.block_id: b for b in parsed.blocks}
        if len(blocks) != len(parsed.blocks):
            raise ExtractionError("INPUT_MAPPING_INVALID")
        previous_end = 0
        for block in parsed.blocks:
            if block.start_char < previous_end or block.end_char > len(parsed.text) or block.end_char <= block.start_char or block.raw_locator.artifact_uri not in allowed_artifacts:
                raise ExtractionError("INPUT_MAPPING_INVALID")
            previous_end = block.end_char
        for chunk in chunks:
            if chunk.start_char < 0 or chunk.end_char <= chunk.start_char or chunk.end_char > len(parsed.text) or chunk.parser_version != created.parser_version or not chunk.block_ids or not set(chunk.block_ids).issubset(blocks):
                raise ExtractionError("INPUT_MAPPING_INVALID")
            if chunk.language != created.language or chunk.raw_locator.artifact_uri not in allowed_artifacts:
                raise ExtractionError("INPUT_MAPPING_INVALID")
            if not covers([(blocks[b].start_char, blocks[b].end_char) for b in chunk.block_ids], chunk.start_char, chunk.end_char):
                raise ExtractionError("INPUT_MAPPING_INVALID")
            for start, end in chunk.context_ranges:
                if start < 0 or end <= start or end > len(parsed.text) or not covers([(b.start_char, b.end_char) for b in parsed.blocks], start, end):
                    raise ExtractionError("INPUT_MAPPING_INVALID")
        for block in parsed.blocks:
            if not covers([(c.start_char, c.end_char) for c in chunks], block.start_char, block.end_char):
                raise ExtractionError("INPUT_MAPPING_INVALID")
        return VerifiedInput(created, manifest, parsed, chunks, digest(source.model_dump()), artifacts)
    except AcquisitionError as exc:
        code = {"CHUNKS_MISSING": "INPUT_CHUNKS_MISSING", "HASH_MISMATCH": "INPUT_HASH_MISMATCH", "OFFSET_MISMATCH": "INPUT_MAPPING_INVALID", "LOCATOR_UNRESOLVED": "LOCATOR_UNRESOLVABLE"}.get(exc.code, "INPUT_" + exc.code)
        raise ExtractionError(code) from exc
    except (FileNotFoundError, OSError) as exc:
        raise ExtractionError("INPUT_ARTIFACT_MISSING") from exc
    except (ValidationError, ValueError, KeyError, UnicodeError, json.JSONDecodeError) as exc:
        if str(exc) == "ARTIFACT_CORRUPTED":
            raise ExtractionError("INPUT_HASH_MISMATCH") from exc
        raise ExtractionError("INPUT_CONTRACT_INVALID") from exc
