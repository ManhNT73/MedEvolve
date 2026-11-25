"""Local extraction agent, baselines, API and review. Paid calls are explicit."""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from medevolve.ingestion.config import load_experiment
from medevolve.ingestion.storage import ArtifactStore, State
from .config import load_profile
from .backends.openai_compatible import OpenAICompatibleBackend
from .backends.openrouter import OpenRouterBackend
from .errors import ExtractionError
from .intake import verify_input
from .repository import ExtractionRepository, VARIANTS
from .schemas import export_schemas
from .runtime import BaselineRuntime
from .adaptive import AdaptiveRuntime
from .reporting import completed_event, export_result, replay, verify_result


def parser():
    root = argparse.ArgumentParser(description="MedEvolve extraction agent, baselines and durable intake")
    root.add_argument("--config", default="configs/experiment.yaml", help="Shared Module 1 storage configuration")
    root.add_argument("--profile", default="configs/extraction/medical-vi-zh-v1.yaml")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Apply shared migrations; does not consume events")
    commands.add_parser("doctor", help="Check exact provider/revision/prices/auth without paid generation")
    schemas = commands.add_parser("schemas")
    schemas.add_argument("--output", default="schemas/extraction")
    intake = commands.add_parser("intake", help="Accept one bounded batch; does not run extraction")
    intake.add_argument("--limit", type=int, default=10)
    intake.add_argument("--variant", choices=VARIANTS, default="EXT-FULL")
    enqueue = commands.add_parser("enqueue", help="Plan units for an existing M1 version")
    enqueue.add_argument("--document-version", required=True)
    enqueue.add_argument("--variant", choices=VARIANTS, default="EXT-FULL")
    verify = commands.add_parser("verify-input")
    verify.add_argument("--document-version", required=True)
    status = commands.add_parser("status")
    status.add_argument("run_id")
    run = commands.add_parser("run", help="Run a selected extraction variant with the shared pilot cap")
    run.add_argument("--document-version", required=True)
    run.add_argument("--variant", choices=VARIANTS, default="EXT-B1-DIRECT")
    serve = commands.add_parser("serve", help="Serve local API and evidence viewer; does not run models")
    serve.add_argument("--host", choices=["127.0.0.1", "localhost"], default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8002)
    worker = commands.add_parser("worker", help="Consume M1 events and execute queued jobs")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--limit", type=int, default=1)
    worker.add_argument("--variant", choices=VARIANTS, default="EXT-FULL")
    review = commands.add_parser("review")
    review.add_argument("--task", required=True)
    review.add_argument("--file", help="JSON ReviewDecision; omit to read the task")
    for name in ("resume", "reprocess", "result", "verify", "replay", "export", "trace"):
        sub = commands.add_parser(name)
        sub.add_argument("run_id")
        if name == "export":
            sub.add_argument("--output", required=True)
        if name == "reprocess":
            sub.add_argument("--reason", required=True)
            sub.add_argument("--reuse-across-models", action="store_true", help="with --reuse-responses: also replay responses of a different model/backend (each replayed attempt keeps its source model); for finishing a run on another model")
            sub.add_argument("--reuse-responses", action="store_true", help="replay validated responses of the parent runs for identical requests (no model call); default: an independent replicate")
    return root


def _backend(profile):
    """OpenRouter by default; a self-hosted OpenAI-compatible router when the profile names an endpoint."""
    if profile.config.backend.exchange:
        from .backends.exchange import ExchangeBackend
        return ExchangeBackend(profile)
    return OpenAICompatibleBackend(profile) if profile.config.backend.endpoint else OpenRouterBackend(profile)


def main(argv=None):
    args = parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    state = None
    backend = None
    try:
        if args.command == "schemas":
            result = {"schemas": export_schemas(args.output), "model_called": False}
        else:
            config, profile = load_experiment(args.config), load_profile(args.profile)
            if args.command == "serve":
                from .api import make_server
                server = make_server(config, profile, host=args.host, port=args.port)
                print(json.dumps({"url": f"http://{args.host}:{server.server_port}", "model_called": False}), flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    server.server_close()
                return 0
            if args.command == "doctor":
                backend = _backend(profile)
                report = backend.doctor()
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0 if report["ready"] else 2
            read_only = args.command in {"verify-input", "status", "result", "verify", "replay", "export", "trace"} or args.command == "review" and not args.file
            state = State(config.state_db, read_only=read_only)
            artifacts = ArtifactStore(config.artifact_root)
            repository = ExtractionRepository(state, artifacts)
            if args.command == "init":
                result = {"migration_version": state.db.execute("PRAGMA user_version").fetchone()[0], "profile_id": profile.config.profile_id, "profile_hash": profile.profile_hash, "model_called": False}
            elif args.command == "intake":
                result = repository.consume_once(profile, limit=args.limit, variant=args.variant)
            elif args.command == "enqueue":
                run = repository.enqueue_version(args.document_version, profile, variant=args.variant)
                result = {"run_id": run["run_id"], "status": run["status"], "checkpoint": json.loads(run["checkpoint"]), "model_called": False}
            elif args.command == "review":
                from .review import ReviewDecision, decide, task_view
                result = decide(repository, args.task, ReviewDecision.model_validate_json(Path(args.file).read_text(encoding="utf-8")), profile) if args.file else task_view(repository, args.task, profile)
            elif args.command == "worker":
                if not 1 <= args.limit <= 100:
                    raise ExtractionError("INTAKE_LIMIT_INVALID")
                backend = _backend(profile)
                reports = []
                while True:
                    repository.consume_once(profile, limit=args.limit, variant=args.variant)
                    repository.consume_lifecycle_once(profile, limit=args.limit, variant=args.variant)
                    jobs = state.rows("SELECT run_id,variant FROM extraction_runs WHERE status IN ('PLANNED','RUNNING','RETRY_WAIT') AND (lease_owner IS NULL OR lease_until<=?) ORDER BY created_at,run_id LIMIT ?", (repository.clock(), args.limit))
                    for job in jobs:
                        runtime_type = BaselineRuntime if job["variant"] == "EXT-B1-DIRECT" else AdaptiveRuntime
                        reports.append(runtime_type(repository, profile, backend).run(job["run_id"]))
                    if args.once:
                        break
                    print(json.dumps({"reports": reports}, ensure_ascii=False), flush=True)
                    reports = []
                    time.sleep(2)
                result = {"reports": reports}
            elif args.command == "status":
                with state.transaction():
                    run = repository.run(args.run_id)
                    result = {"run_id": run["run_id"], "status": run["status"], "document_version_id": run["document_version_id"], "variant": run["variant"], "checkpoint": json.loads(run["checkpoint"]), "budget": json.loads(run["budget"]), "units": len(repository.units(run["run_id"])), "model_called": bool(state.one("SELECT COUNT(*) AS n FROM extraction_attempts WHERE run_id=? AND status!='PREPARED'", (run["run_id"],))["n"])}
            elif args.command in {"run", "resume", "reprocess"}:
                if args.command == "reprocess":
                    parent = repository.run(args.run_id)
                    if not args.reason.strip() or len(args.reason) > 500:
                        raise ExtractionError("REPROCESS_REQUEST_INVALID")
                    generation = state.one("SELECT COALESCE(MAX(generation),0)+1 AS n FROM extraction_runs WHERE document_version_id=?", (parent["document_version_id"],))["n"]
                    new = repository.enqueue_version(parent["document_version_id"], profile, variant=parent["variant"], generation=generation, parent_run_id=args.run_id)
                    with state.transaction():
                        state.db.execute("UPDATE extraction_runs SET checkpoint=json_set(checkpoint,'$.reprocess_reason',?,'$.reuse_lineage',json(?)) WHERE run_id=?", (args.reason, json.dumps("any_model" if args.reuse_responses and args.reuse_across_models else bool(args.reuse_responses)), new["run_id"]))
                        state.audit("operator", "EXTRACTION_REPROCESS_REQUESTED", details={"parent_run_id": args.run_id, "extraction_run_id": new["run_id"], "reason": args.reason, "reuse_responses": args.reuse_responses, "reuse_across_models": args.reuse_across_models})
                    run_id = new["run_id"]
                else:
                    run_id = repository.enqueue_version(args.document_version, profile, variant=args.variant)["run_id"] if args.command == "run" else args.run_id
                backend = _backend(profile)
                runtime_type = BaselineRuntime if repository.run(run_id)["variant"] == "EXT-B1-DIRECT" else AdaptiveRuntime
                result = runtime_type(repository, profile, backend).run(run_id)
            elif args.command == "trace":
                with state.transaction():
                    repository.run(args.run_id)
                    result = {"run_id": args.run_id, "attempts": state.rows("SELECT attempt_id,unit_id,kind,status,error_code,request_uri,response_uri,usage,accounting_status FROM extraction_attempts WHERE run_id=? ORDER BY created_at,attempt_id", (args.run_id,)), "model_called": False}
            elif args.command in {"result", "verify", "replay", "export"}:
                with state.transaction():
                    if args.command == "result":
                        result = artifacts.load(completed_event(repository, args.run_id)["result_uri"])
                    elif args.command == "verify":
                        verified = verify_result(repository, args.run_id, profile)
                        result = {"run_id": args.run_id, "result_valid": True, "mentions": len(verified.mentions), "claims": len(verified.claims), "model_called": False}
                    elif args.command == "replay":
                        result = replay(repository, args.run_id, profile)
                    else:
                        result = export_result(repository, args.run_id, profile, args.output)
            else:
                with state.transaction():
                    row = state.one("SELECT payload FROM document_versions WHERE document_version_id=?", (args.document_version,))
                    if row is None:
                        raise ExtractionError("DOCUMENT_VERSION_NOT_FOUND")
                    verified = verify_input(state, artifacts, json.loads(row["payload"]), profile)
                    result = {"document_version_id": verified.event.document_version_id, "chunks": len(verified.chunks), "input_manifest_hash": verified.manifest_hash, "chunk_manifest_hash": verified.chunk_manifest_hash, "input_valid": True, "model_called": False}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "worker":
            return 2 if any(r["status"] != "COMPLETED" for r in result["reports"]) else 0
        return 2 if args.command in {"run", "resume", "reprocess"} and result["status"] != "COMPLETED" else 0
    except ExtractionError as exc:
        print(json.dumps({"error": exc.code, "details": exc.details}, ensure_ascii=False))
        return 2
    except (ValidationError, ValueError, OSError, sqlite3.Error):
        print(json.dumps({"error": "CONFIG_OR_STORAGE_INVALID"}))
        return 2
    finally:
        if state is not None:
            state.close()
        if backend is not None:
            backend.close()
