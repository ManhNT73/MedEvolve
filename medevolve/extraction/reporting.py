"""Read-only result verification/export/replay; never acknowledges upstream events."""
import json
from pathlib import Path

from medevolve.ingestion.models import digest
from medevolve.ingestion.storage import atomic_json
from .contracts import validate_completed
from .errors import ExtractionError
from .intake import verify_input
from .assertion import assertion_findings, check_assertions
from .context import check_table_rows
from .gates import UnitRecords, canonicalize, check_semantics, merge_checks, reduce_records
from .models import ExtractionDraft, ExtractionUnit, SupportCheck
from .config import LoadedProfile, ExtractionProfile, EntityRegistry, RelationRegistry, QualifierRegistry
from .repository import profile_hash
from .salvage import keep_unverified, rejected_ids, resolve_type_conflicts, salvage_draft, supported_ids, unverified_ids


def historical_profile(run, profile):
    if profile is not None and profile_hash(profile,run["variant"]) == run["profile_hash"]:
        return profile
    snapshot = json.loads(run["profile"])
    registries = snapshot["registries"]
    archived = LoadedProfile(ExtractionProfile.model_validate(snapshot["config"]),EntityRegistry.model_validate(registries["entities"]),RelationRegistry.model_validate(registries["relations"]),QualifierRegistry.model_validate(registries["qualifiers"]),snapshot_override=snapshot)
    if profile_hash(archived,run["variant"]) != run["profile_hash"]:
        raise ExtractionError("PROFILE_SNAPSHOT_INVALID")
    return archived


def completed_event(repository, run_id):
    repository.run(run_id)
    row = repository.state.one("SELECT payload FROM outbox_events WHERE aggregate_id=? AND event_type='extraction.completed'", (run_id,))
    if row is None:
        raise ExtractionError("RESULT_NOT_COMMITTED")
    return json.loads(row["payload"])


def verify_result(repository, run_id, profile):
    run = repository.run(run_id)
    profile = historical_profile(run,profile)
    event = completed_event(repository, run_id)
    verified = verify_input(repository.state, repository.artifacts, json.loads(run["input_snapshot"])["event"], profile, require_provider=False)
    result = validate_completed(event, repository.artifacts, verified, profile, variant=run["variant"])
    stored = repository.state.one("SELECT * FROM extraction_results WHERE run_id=?", (run_id,))
    if run["status"] != "COMPLETED" or run["profile_hash"] != result.extraction_profile_hash or run["document_version_id"] != event["document_version_id"] or stored["result_hash"] != event["result_hash"] or stored["result_uri"] != event["result_uri"]:
        raise ExtractionError("RESULT_COMMIT_INCONSISTENT")
    return result


def replay(repository, run_id, profile):
    result = verify_result(repository, run_id, profile)
    run = repository.run(run_id)
    profile = historical_profile(run,profile)
    verified = verify_input(repository.state, repository.artifacts, json.loads(run["input_snapshot"])["event"], profile, require_provider=False)
    trace = repository.artifacts.load(result.model_metadata.trace_uri)
    calls = {c["attempt_id"]: c for c in trace["calls"]}
    for call in trace["calls"]:
        request = repository.artifacts.read(call["request_uri"])
        if digest(request) != call["request_hash"]:
            raise ExtractionError("TRACE_REQUEST_HASH_MISMATCH")
        if call["response_uri"]:
            repository.artifacts.read(call["response_uri"])
    groups = []
    for output in trace["unit_outputs"]:
        report = repository.artifacts.load(output["gate_report_uri"])
        unit = ExtractionUnit.model_validate(repository.artifacts.load(report["unit_uri"]))
        if unit.unit_id != output["unit_id"] or unit.document_version_id != result.document_version_id:
            raise ExtractionError("TRACE_UNIT_MISMATCH")
        for segment in unit.segments:
            if unit.text[segment.unit_start:segment.unit_end] != verified.parsed.text[segment.document_start:segment.document_end]:
                raise ExtractionError("INPUT_MAPPING_INVALID")
        producer = calls[output["draft_attempt_id"]]
        response = repository.artifacts.load(producer["response_uri"])
        if report.get("salvage"):
            # Settled by rule (DROP_FAILED): the same cut of the same draft, every kept record supported by
            # one of the recorded support checks.
            salvage = report["salvage"]
            if any(calls[i]["kind"] != "CHECK" for i in salvage["check_attempt_ids"]):
                raise ExtractionError("TRACE_GATE_REPLAY_MISMATCH")
            draft = None if producer["kind"] == "RULE" else ExtractionDraft.model_validate_json(response["content"])
            records = salvage_draft(draft, verified, unit, run_id, profile, exclude=set(salvage["excluded_draft_ids"])).records
            checks = [SupportCheck.model_validate_json(repository.artifacts.load(calls[i]["response_uri"])["content"]) for i in salvage["check_attempt_ids"]]
            supported = set().union(*(supported_ids(c, records, verified, unit) for c in checks)) if checks else set()
            if keep_unverified(profile):
                # KEEP_FLAGGED: no kept record rejected by a check, and the unverified ones are the recorded list.
                rejected = set().union(*(rejected_ids(c, records, unit) for c in checks)) if checks else set()
                problem = any(i in rejected and i not in supported for i in records.record_ids()) or \
                    unverified_ids(records, checks, verified, unit) != salvage.get("unverified_record_ids", [])
            else:
                problem = any(i not in supported for i in records.record_ids())
            if records.model_dump() != repository.artifacts.load(output["records_uri"]) or problem:
                raise ExtractionError("TRACE_GATE_REPLAY_MISMATCH")
            groups.append(records)
            continue
        draft = ExtractionDraft.model_validate(repository.artifacts.load(response["candidate_uri"])) if producer["kind"] == "REVIEW" else ExtractionDraft.model_validate_json(response["content"])
        records = canonicalize(draft, verified, unit, run_id, profile)
        check_table_rows(verified, unit, records,require_relations=profile.snapshot['runtime_version'] not in {'extraction-agent-v1','extraction-agent-v2'})
        if report.get("human_review"):
            # A reviewer's correction: mechanical gates replayed, rule findings must equal the recorded warnings.
            if producer["kind"] != "REVIEW" or output["check_attempt_id"] != output["draft_attempt_id"] or assertion_findings(records, verified, profile.rules) != report["human_review"]["warnings"] or records.model_dump() != repository.artifacts.load(output["records_uri"]):
                raise ExtractionError("TRACE_GATE_REPLAY_MISMATCH")
            groups.append(records)
            continue
        check_assertions(records, verified, profile.rules)
        # A check completed by a second call for the records the first left out (v5): both are replayed and merged.
        part_ids = report.get("check_attempt_ids") or [output["check_attempt_id"]]
        if part_ids[-1] != output["check_attempt_id"] or len(part_ids) > 2 or any(calls[i]["kind"] != "CHECK" for i in part_ids):
            raise ExtractionError("TRACE_GATE_REPLAY_MISMATCH")
        parts = [SupportCheck.model_validate_json(repository.artifacts.load(calls[i]["response_uri"])["content"]) for i in part_ids]
        check = parts[0] if len(parts) == 1 else merge_checks(*parts)
        check_semantics(check, records, verified, unit)
        if records.model_dump() != repository.artifacts.load(output["records_uri"]) or check.model_dump() != report["semantic_verdict"]:
            raise ExtractionError("TRACE_GATE_REPLAY_MISMATCH")
        groups.append(records)
    if profile.config.on_unresolved == "DROP_FAILED":
        groups, _ = resolve_type_conflicts(groups)
    reduced = reduce_records(groups)
    published = UnitRecords.model_validate({name: getattr(result, name) for name in UnitRecords.model_fields})
    if reduced != published or len(groups) != result.coverage.required_units:
        raise ExtractionError("TRACE_REDUCE_REPLAY_MISMATCH")
    return {"run_id": run_id, "verified": True, "gates_replayed": len(groups), "reduce_replayed": True, "attempts": len(trace["calls"]), "result_hash": digest(result.model_dump()), "model_called": False}


def export_result(repository, run_id, profile, output):
    result = verify_result(repository, run_id, profile)
    output = Path(output)
    atomic_json(output / "result.json", result.model_dump())
    atomic_json(output / "event.json", completed_event(repository, run_id))
    atomic_json(output / "trace.json", repository.artifacts.load(result.model_metadata.trace_uri))
    return {"run_id": run_id, "output": str(output), "model_called": False}
