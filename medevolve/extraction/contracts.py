"""Consumer-side structural and exact-source checks; no medical adjudication."""
from pydantic import ValidationError

from medevolve.ingestion.models import canonical, digest
from .errors import ExtractionError
from .grounding import locator_for
from .models import ExtractionCompleted, ExtractionResult
from .repository import profile_hash


def validate_completed(event, artifacts, verified, profile, *, variant="EXT-FULL"):
    try:
        completed = ExtractionCompleted.model_validate(event)
        raw = artifacts.read(completed.result_uri)
        if digest(raw) != completed.result_hash:
            raise ExtractionError("RESULT_HASH_MISMATCH")
        result = ExtractionResult.model_validate_json(raw)
        if canonical(result.model_dump()) != raw:
            raise ExtractionError("RESULT_NOT_CANONICAL")
        expected = (completed.extraction_run_id, completed.document_version_id, completed.extraction_profile_hash)
        if (result.extraction_run_id, result.document_version_id, result.extraction_profile_hash) != expected or result.document_version_id != verified.event.document_version_id or result.source_id != verified.event.source_id or result.language != verified.event.language:
            raise ExtractionError("RESULT_IDENTITY_MISMATCH")
        if result.input_manifest_hash != verified.manifest_hash or result.chunk_manifest_hash != verified.chunk_manifest_hash or result.extraction_profile_hash != profile_hash(profile, variant):
            raise ExtractionError("RESULT_INPUT_PROFILE_MISMATCH")
        if completed.mention_count != len(result.mentions) or completed.claim_count != len(result.claims):
            raise ExtractionError("RESULT_COUNTS_MISMATCH")
        if result.model_metadata.registry_hash != profile.registry_hash or result.model_metadata.schema_hash != digest(ExtractionResult.model_json_schema()):
            raise ExtractionError("RESULT_METADATA_MISMATCH")
        backend = profile.config.backend
        if (result.model_metadata.provider, result.model_metadata.model_id, result.model_metadata.model_revision) != (backend.provider, backend.model_id, backend.revision):
            raise ExtractionError("RESULT_METADATA_MISMATCH")
        artifacts.read(result.model_metadata.trace_uri)
        blocks = {b.block_id: b for b in verified.parsed.blocks}
        chunk_ids = {c.chunk_id for c in verified.chunks}
        evidence = {e.evidence_id: e for e in result.evidence_spans}
        mentions = {m.mention_id: m for m in result.mentions}
        for span in result.evidence_spans:
            if verified.parsed.text[span.start_char:span.end_char] != span.quote or not set(span.origin_chunk_ids).issubset(chunk_ids):
                raise ExtractionError("EVIDENCE_NOT_FOUND")
            if not set(span.block_ids).issubset(blocks):
                raise ExtractionError("LOCATOR_UNRESOLVABLE")
            source_blocks = [blocks[b] for b in span.block_ids]
            if not any(b.start_char <= span.start_char and span.end_char <= b.end_char for b in source_blocks):
                raise ExtractionError("INPUT_MAPPING_INVALID")
            from .context import cell_locator
            expected_locators = [(cell_locator(verified, b, span.start_char, span.end_char) if b.table is not None else locator_for(b, verified.event.parser_version)).model_dump() for b in source_blocks]
            if [loc.model_dump() for loc in span.raw_locators] != expected_locators:
                raise ExtractionError("LOCATOR_UNRESOLVABLE")
        for mention in result.mentions:
            if verified.parsed.text[mention.start_char:mention.end_char] != mention.surface or mention.entity_type not in profile.entities.eligible_types or not set(mention.origin_chunk_ids).issubset(chunk_ids):
                raise ExtractionError("MENTION_SOURCE_MISMATCH")
            if not any(evidence[e].start_char <= mention.start_char and mention.end_char <= evidence[e].end_char for e in mention.evidence_ids):
                raise ExtractionError("MENTION_EVIDENCE_MISMATCH")
        for description in result.descriptions:
            if not any(description.text == evidence[link.evidence_id].quote for link in description.evidence_links):
                raise ExtractionError("DESCRIPTION_NOT_EXTRACTIVE")
        for claim in result.claims:
            if not profile.permits_pair(claim.predicate, mentions[claim.subject_mention_id].entity_type, mentions[claim.object_mention_id].entity_type):
                raise ExtractionError("RELATION_TYPE_INVALID")
            if claim.source_context.published_at != verified.event.published_at or claim.source_context.updated_at_source != verified.event.updated_at_source:
                raise ExtractionError("SOURCE_DATES_MISMATCH")
            for qualifier in claim.qualifiers:
                if qualifier.type not in profile.qualifiers.types or qualifier.value_text != qualifier.surface or not any(qualifier.surface in evidence[e].quote for e in qualifier.evidence_ids):
                    raise ExtractionError("QUALIFIER_SOURCE_MISMATCH")
        return result
    except (ValidationError, ValueError, KeyError, OSError) as exc:
        raise ExtractionError("RESULT_CONTRACT_INVALID") from exc
