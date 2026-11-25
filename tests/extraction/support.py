"""Synthetic result producer and read-only Module 3 stub, never runtime code."""
import json
import shutil
from dataclasses import replace
from pathlib import Path

import yaml

from medevolve.extraction.config import load_profile
from medevolve.extraction.contracts import validate_completed
from medevolve.extraction.grounding import evidence_for
from medevolve.extraction.intake import verify_input
from medevolve.extraction.models import ExtractionCompleted, ExtractionResult, QuoteHint
from medevolve.extraction.repository import ExtractionRepository
from medevolve.ingestion.models import canonical, digest, utcnow


ROUTER_PROFILE = Path("configs/extraction/medical-vi-zh-9router.yaml")


def _merge(base, changes):
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        elif value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def router_profile(tmp_path, changes):
    """The 9router profile with `changes` merged in (None removes a key), written next to copies of
    its registries so `load_profile` resolves them like a profile in configs/extraction."""
    data = _merge(yaml.safe_load(ROUTER_PROFILE.read_text(encoding="utf-8")), changes)
    for name in (data.get("entity_registry", "entity_registry.v1.yaml"), data.get("relation_registry", "relation_registry.v1.yaml"),
                 data.get("qualifier_registry", "qualifier_registry.v1.yaml")):
        shutil.copy(ROUTER_PROFILE.parent / name, tmp_path / name)
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def prepared(lab, language="vi"):
    env, pipeline, source, _ = lab
    if language == "zh":
        source, _ = env.setup(pipeline, language)
    run_id = pipeline.create_run(source.source_id)
    pipeline.baseline(run_id)
    event = json.loads(pipeline.state.one("SELECT payload FROM outbox_events WHERE event_type='document.version.created' AND aggregate_id IN (SELECT document_version_id FROM document_versions WHERE document_id IN (SELECT document_id FROM documents WHERE source_id=?))", (source.source_id,))["payload"])
    profile = load_profile()
    profile = replace(profile, config=profile.config.model_copy(update={"backend": profile.config.backend.model_copy(update={"provider": "synthetic-stub", "model_id": "no-model-called", "revision": "fixture-v1"})}))
    verified = verify_input(pipeline.state, pipeline.artifacts, event, profile)
    repository = ExtractionRepository(pipeline.state, pipeline.artifacts)
    return pipeline, event, profile, verified, repository


def sample_result(verified, run, profile, units):
    unit = next(u for u in units if any(s.role == "PRIMARY" and next(b for b in verified.parsed.blocks if b.block_id == s.block_id).block_type == "paragraph" for s in u.segments))
    block = next(b for b in verified.parsed.blocks if b.block_type == "paragraph")
    span = evidence_for(verified, unit, QuoteHint(quote=block.text, block_id=block.block_id))
    vi = verified.event.language == "vi"
    surfaces = ["Bệnh", "sốt", "trẻ em"] if vi else ["发热", "头痛"]
    types = ["DISEASE_OR_SYNDROME", "SYMPTOM_OR_SIGN", "POPULATION"] if vi else ["SYMPTOM_OR_SIGN", "SYMPTOM_OR_SIGN"]
    mentions = []
    for index, (surface, entity_type) in enumerate(zip(surfaces, types)):
        start = verified.parsed.text.index(surface, block.start_char)
        mentions.append({"mention_id": f"mention_{index}", "surface": surface, "entity_type": entity_type, "language": verified.event.language, "start_char": start, "end_char": start + len(surface), "origin_chunk_ids": span.origin_chunk_ids, "evidence_ids": [span.evidence_id]})
    qualifiers = [{"type": "POPULATION", "surface": "trẻ em", "value_text": "trẻ em", "applies_to": "CLAIM", "mention_id": "mention_2", "evidence_ids": [span.evidence_id]}] if vi else []
    links = [{"evidence_id": span.evidence_id, "field_path": "predicate", "role": "RELATION_CUE", "stance": "SUPPORTS"}, {"evidence_id": span.evidence_id, "field_path": "modality", "role": "MODALITY_CUE", "stance": "SUPPORTS"}]
    if vi:
        links.append({"evidence_id": span.evidence_id, "field_path": "qualifiers[0]", "role": "QUALIFIER", "stance": "SUPPORTS"})
    return ExtractionResult.model_validate({
        "extraction_run_id": run["run_id"], "document_version_id": verified.event.document_version_id,
        "source_id": verified.event.source_id, "language": verified.event.language,
        "input_manifest_hash": verified.manifest_hash, "chunk_manifest_hash": verified.chunk_manifest_hash,
        "extraction_profile_hash": run["profile_hash"], "mentions": mentions, "mention_links": [],
        "descriptions": [{"description_candidate_id": "desc_0", "subject_mention_id": "mention_0", "text": block.text, "description_type": "CHARACTERIZATION", "language": verified.event.language, "evidence_links": [{"evidence_id": span.evidence_id, "field_path": "text", "role": "CONTEXT", "stance": "SUPPORTS"}]}],
        "claims": [{"claim_candidate_id": "claim_0", "subject_mention_id": "mention_0", "object_mention_id": "mention_1", "predicate": "HAS_SYMPTOM" if vi else "ASSOCIATION", "polarity": "POSITIVE", "modality": "POSSIBLE", "statement_kind": "DESCRIPTIVE", "qualifiers": qualifiers, "evidence_links": links, "source_context": {"document_version_id": verified.event.document_version_id, "source_id": verified.event.source_id, "published_at": verified.event.published_at, "updated_at_source": verified.event.updated_at_source, "attribution": "DOCUMENT_AUTHOR", "author_stance": "ASSERTS", "citation_refs": []}}],
        "evidence_spans": [span.model_dump()],
        "coverage": {"required_units": len(units), "passed_units": len(units), "empty_valid_units": 0, "unresolved_units": 0},
        "gate_report": {"status": "PASS", "issues": []}, "uncertainty_notes": [],
        "model_metadata": {"provider": "synthetic-stub", "model_id": "no-model-called", "model_revision": "fixture-v1", "prompt_hash": digest("synthetic"), "examples_hash": digest("synthetic"), "schema_hash": digest(ExtractionResult.model_json_schema()), "registry_hash": profile.registry_hash, "parameters": {}, "tool_versions": {"fixture": "v1"}, "trace_uri": "artifact://sha256/" + digest("synthetic-trace")},
    })


def completed_event(result, artifacts):
    artifacts.put(b"synthetic-trace")
    payload = canonical(result.model_dump())
    return ExtractionCompleted(event_id="event_synthetic_result", extraction_run_id=result.extraction_run_id, document_version_id=result.document_version_id, result_uri=artifacts.put(payload), result_hash=digest(payload), extraction_profile_hash=result.extraction_profile_hash, mention_count=len(result.mentions), claim_count=len(result.claims), completed_at=utcnow()).model_dump()


def module3_stub(event, artifacts, verified, profile):
    # Returning the full object proves assertion/context fields survive handoff.
    return validate_completed(event, artifacts, verified, profile)
