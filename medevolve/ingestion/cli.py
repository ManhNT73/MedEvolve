from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml
from filelock import Timeout

from . import models
from .config import initialize, load_experiment, load_sources
from .controller import run_agent
from .diagnostics import check_setup
from .handoff import verify_run
from .models import SourceAdapter, canonical
from .network import AcquisitionError
from .reporting import export_run, replay, run_report
from .runtime import Pipeline
from .storage import ArtifactStore, State, atomic_json


def parser():
    root = argparse.ArgumentParser(description="MedEvolve monitoring and acquisition")
    root.add_argument("--config", default="configs/experiment.yaml")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="Check model/provider/API key without paid generation")
    for name in ("init", "survey", "run", "monitor"):
        sub = commands.add_parser(name)
        selection = sub.add_mutually_exclusive_group(required=True)
        selection.add_argument("--all", action="store_true")
        selection.add_argument("--source")
        if name in {"run", "monitor"}:
            sub.add_argument("--variant", choices=["ACQ-B0", "ACQ-B1", "ACQ-Full"], default="ACQ-B0")
            sub.add_argument("--mode", choices=["bootstrap", "incremental", "refresh", "archive"], default="incremental")
        if name == "monitor":
            sub.add_argument("--poll-seconds", type=float, default=60)
            sub.add_argument("--once", action="store_true")
    resume = commands.add_parser("resume")
    resume.add_argument("run_id")
    resume.add_argument("--degraded", action="store_true", help="Execute only a previously persisted fixed plan")
    review = commands.add_parser("review")
    review.add_argument("--task")
    review.add_argument("--decision", choices=["accept", "reject"])
    review.add_argument("--reason")
    review.add_argument("--candidate")
    review.add_argument("--report")
    review.add_argument("--expected-active")
    for name in ("export", "replay", "verify"):
        sub = commands.add_parser(name)
        sub.add_argument("run_id")
        if name == "export":
            sub.add_argument("--output", required=True)
    propose = commands.add_parser("adapter-propose")
    propose.add_argument("--file", required=True)
    propose.add_argument("--parent")
    test = commands.add_parser("adapter-test")
    test.add_argument("candidate_id")
    test.add_argument("--fixture-set", required=True)
    schemas = commands.add_parser("schemas")
    schemas.add_argument("--output", default="data/schemas")
    artifact = commands.add_parser("artifact-import")
    artifact.add_argument("file")
    return root


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str), flush=True)


def select_sources(sources, args):
    selected = sources if args.all else [s for s in sources if s.source_id == args.source]
    if args.all and args.command in {"run", "monitor"}:
        selected = [s for s in selected if s.policy.enabled]
    if not selected:
        raise AcquisitionError("UNKNOWN_OR_DISABLED_SOURCE")
    return selected


def main(argv=None):
    args = parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    state = None
    try:
        if args.command == "schemas":
            names = ["SourceAdapter", "ParsedDocument", "AcquisitionPlan", "AcquisitionDecision", "ToolObservation", "AcquisitionManifest", "DocumentChunk", "DocumentVersionCreated", "DocumentRevisionEvent", "DocumentSourceRemoved", "ControllerDraft", "Experiment", "Source"]
            for name in names:
                atomic_json(Path(args.output) / (name + ".schema.json"), getattr(models, name).model_json_schema())
            emit({"schemas": names})
            return
        if args.command == "doctor":
            report = check_setup(args.config)
            emit(report)
            if not report["ready"]:
                raise SystemExit(2)
            return
        experiment = load_experiment(args.config)
        sources = load_sources(experiment.registry)
        read_only = args.command in {"verify", "export", "replay"}
        state, artifacts = State(experiment.state_db, read_only=read_only), ArtifactStore(experiment.artifact_root)
        pipeline = Pipeline(state, artifacts, experiment)
        with state.transaction() if read_only else state.runner_lock():
            if not read_only:
                for source in sources:
                    pipeline.register(source)
            if args.command == "init":
                emit(initialize(pipeline, select_sources(sources, args)))
            elif args.command == "artifact-import":
                emit({"artifact_uri": artifacts.put(Path(args.file).read_bytes())})
            elif args.command == "survey":
                for source in select_sources(sources, args):
                    report = pipeline.survey(source.source_id)
                    atomic_json(Path(experiment.report_dir) / "surveys" / (source.source_id + ".json"), report)
                    emit(report)
                latest = [json.loads(row["payload"]) for row in state.rows("SELECT s.payload FROM surveys s JOIN (SELECT source_id,MAX(created_at) AS latest FROM surveys GROUP BY source_id) x ON s.source_id=x.source_id AND s.created_at=x.latest")]
                atomic_json(Path(experiment.report_dir) / "surveys.json", latest)
            elif args.command in {"run", "monitor"}:
                selected = select_sources(sources, args)
                failed = False
                while True:
                    for source in selected:
                        if args.command == "monitor":
                            due_modes = []
                            for mode, interval in (("incremental", source.policy.discovery_interval_seconds), ("refresh", source.policy.revisit_interval_seconds), ("archive", source.policy.archive_interval_seconds)):
                                last = state.one("SELECT started_at FROM ingestion_runs WHERE source_id=? AND mode=? ORDER BY started_at DESC LIMIT 1", (source.source_id, mode))
                                if not last or (datetime.now(timezone.utc) - datetime.fromisoformat(last["started_at"])).total_seconds() >= interval:
                                    due_modes.append(mode)
                        else:
                            due_modes = [args.mode]
                        for mode in due_modes:
                            try:
                                run_id = pipeline.create_run(source.source_id, mode, args.variant)
                                result = pipeline.baseline(run_id) if args.variant == "ACQ-B0" else run_agent(pipeline, run_id)
                                emit(run_report(pipeline, run_id))
                                failed |= result["status"] != "COMPLETED_SCOPE"
                            except AcquisitionError as exc:
                                emit({"source_id": source.source_id, "error_code": exc.code, "details": exc.details})
                                failed = True
                    if args.command == "run" or args.once:
                        if failed:
                            raise SystemExit(1)
                        break
                    if args.poll_seconds <= 0:
                        raise ValueError("poll-seconds must be positive")
                    time.sleep(args.poll_seconds)
            elif args.command == "resume":
                run = pipeline.run(args.run_id)
                # Hard exhausted budgets/deadlines cannot be reset by resume.
                if run["status"] in {"BUDGET_EXHAUSTED", "COMPLETED_SCOPE"}:
                    emit(run_report(pipeline, args.run_id))
                    return
                state.db.execute("UPDATE ingestion_runs SET status='OBSERVING',finished_at=NULL WHERE run_id=?", (args.run_id,))
                if args.degraded:
                    from .controller import run_fixed_plan
                    if not pipeline.checkpoint(args.run_id).get("fixed_actions"):
                        raise AcquisitionError("NO_APPROVED_FIXED_PLAN")
                    run_fixed_plan(pipeline, args.run_id)
                    state.db.execute("UPDATE ingestion_runs SET result=? WHERE run_id=?", (canonical({"execution_mode": "DEGRADED_DETERMINISTIC"}).decode(), args.run_id))
                elif run["variant"] == "ACQ-B0":
                    pipeline.baseline(args.run_id)
                else:
                    run_agent(pipeline, args.run_id)
                emit(run_report(pipeline, args.run_id))
            elif args.command == "adapter-propose":
                adapter = SourceAdapter.model_validate(yaml.safe_load(Path(args.file).read_text(encoding="utf-8")))
                emit({"candidate_id": pipeline.propose(adapter.source_id, adapter, args.parent)})
            elif args.command == "adapter-test":
                emit(pipeline.test_adapter(args.candidate_id, args.fixture_set))
            elif args.command == "review":
                if args.candidate:
                    if not args.reason or args.decision != "accept" or not args.report:
                        raise ValueError("Adapter activation requires --decision accept, --reason and --report")
                    pipeline.activate(args.candidate, args.report, args.expected_active)
                    state.audit("researcher", "ADAPTER_REVIEW", details={"reason": args.reason, "candidate_id": args.candidate})
                    emit({"activated": args.candidate})
                elif args.task and args.decision:
                    if not args.reason:
                        raise ValueError("Review decision requires --reason")
                    task = state.one("SELECT * FROM acquisition_review_tasks WHERE task_id=?", (args.task,))
                    if not task or task["status"] != "OPEN":
                        raise AcquisitionError("REVIEW_NOT_OPEN")
                    # Resolving a review never overrides a quality gate or source policy.
                    state.db.execute("UPDATE acquisition_review_tasks SET status=?,resolution=? WHERE task_id=?", ("ACCEPTED" if args.decision == "accept" else "REJECTED", args.reason, args.task))
                    state.audit("researcher", "REVIEW_RESOLVED", task["source_id"], task["run_id"], {"task_id": args.task, "decision": args.decision, "reason": args.reason})
                    emit({"task_id": args.task, "decision": args.decision})
                else:
                    emit(state.rows("SELECT * FROM acquisition_review_tasks WHERE status='OPEN' ORDER BY created_at"))
            elif args.command == "export":
                emit(export_run(pipeline, args.run_id, args.output))
            elif args.command == "replay":
                emit(replay(pipeline, args.run_id))
            elif args.command == "verify":
                emit(verify_run(pipeline, args.run_id))
    except (AcquisitionError, ValueError, OSError, Timeout) as exc:
        emit({"error_code": getattr(exc, "code", type(exc).__name__), "detail": str(exc), "details": getattr(exc, "details", {})})
        raise SystemExit(2) from exc
    finally:
        if state:
            state.close()
