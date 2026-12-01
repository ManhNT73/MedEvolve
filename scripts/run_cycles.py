"""Replay a record stream over update cycles t = 1..T (paper §2) for one configuration.

Usage:
  python scripts/run_cycles.py --stream tests/fixtures/cycles/stream_demo.json \
      --kg tests/fixtures/enrichment/kg_snapshot.json --variant full \
      --auto-accept-tier TIER_DEMO_TRUSTED --review approve-all [--cycles 3] [--out out/cycles_full]

  # experiment: human reviewers + Module 3 on G_{t-1}
  python scripts/run_cycles.py --stream out/live/stream.json --kg out/live/kg_initial.json --variant full \
      --mesh-desc-xml data/mesh/desc2026.xml --alignment-policy configs/alignment_policy.9router.yaml \
      --llm-cache out/live/llm_cache.json --review-file review/full.json [--max-requests 20] [--out out/exp_full]

Variants (same records, cycles, MeSH release):
  full           Module 3, all validation gates, review between cycles
  wo_alignment   exact lexical matching instead of Module 3 (always on G_{t-1}; MeSH: --mesh-desc-xml /
                 --mesh, default = the MeSH records of --kg)
  wo_validation  structural checks only (no source reliability / judge / corroboration / human review)

Module 3 (full, wo_validation): --align live runs it on G_{t-1} in every cycle, so local aliases and
concepts approved by reviewers reach later alignments (paper §2); it needs the MeSH release (the KG
projection has no concept structure). --align stream replays the alignments stored in the stream file
(computed once, on the graph of the run that built it). Default: live with --review-file, else stream.
  LLM agent policy: answers come from --llm-cache; a miss calls the model only with --max-requests N
  (cap across runs, ledger next to the review file / --out), else the mention degrades to the rule
  verdict + review. Every Module 3 decision is recorded (next to the review file: <F>.alignments.jsonl),
  keyed by the content of the graph it read: a replayed cycle gets the same decisions back without a
  model call. --retry-degraded decides DEGRADED mentions again (provider error / cap reached).

Module 4 agent (--enrichment-policy configs/enrichment_policy.agent.yaml): decides concept identity before
a new concept is proposed (CREATE / SAME_AS a local concept / REVIEW). It shares the answer cache
(--llm-cache) and the request cap (--max-requests, one ledger) with Module 3; without --max-requests a
cache miss falls back to the rule decision (reason AGENT_UNAVAILABLE). Its decisions are stored with the
proposals: replaying a cycle with the same cache gives the same proposals without model calls.

Module 5 agent (--policy configs/validation_policy.agent.yaml): an LLM judge decides whether the quoted
evidence supports each description / claim (V4). Its answers are cached (--judge-cache, default next to the
review file / --out) and it shares the request cap (--max-requests) with Module 3/4; a miss without allowed
calls = verdict ERROR -> PENDING_REVIEW (never support). The default policy keeps the lexical judge
(deterministic baseline, no model call).

Reviewers between cycles:
  --review-file F   human reviewers through a JSON decision file (one file per configuration). The run
                    replays from G_0, applies the decisions recorded in F, and stops after the first cycle
                    with undecided tasks: they are written to F ("decision": null + context). Fill
                    decision (APPROVE | REJECT | DEFER), reviewer and reason, then run the same command
                    again. Exit code 3 = awaiting review, 2 = refused (other experiment, replay diverged,
                    invalid entry, missing MeSH), 0 = all cycles ran. See medevolve/evaluation/review_file.py.
  --review approve-all   demo only (not a clinical judgement); `none` leaves deferred proposals pending.

Timestamps come from a logical clock pinned to the stream (same inputs + decisions = same outputs).
Outputs (with --out, only once all cycles ran): reports.json (per cycle, per step: graph version
(t, j), Δ+/Δ-, codes), metrics.json (N_con, N_rel, A_align, review task counts), kg_after.json,
relations.json (accepted relations with their quoted evidence, input of the blinded review).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.alignment import load_alignment_config  # noqa: E402
from medevolve.alignment.service import build_adjudicator  # noqa: E402
from medevolve.enrichment import load_policy_config  # noqa: E402
from medevolve.evaluation import (  # noqa: E402
    ReviewFile,
    ReviewFileError,
    Variant,
    accepted_relations,
    experiment_identity,
    run_experiment,
)
from medevolve.evolution import load_evolution_config  # noqa: E402
from medevolve.llm import (  # noqa: E402
    CacheOnlyChatClient,
    CappedChatClient,
    FileResponseCache,
    InMemoryResponseCache,
    chat_client_for,
)
from medevolve.mesh import load_mesh_json, load_nlm_xml, nlm_release_names, with_mesh_records  # noqa: E402
from medevolve.orchestration import ServiceAligner, approve_all  # noqa: E402
from medevolve.orchestration.stream import load_stream  # noqa: E402
from medevolve.persistence.alignment_records import AlignmentRecordStore  # noqa: E402
from medevolve.validation import ValidationPolicyConfig, build_judge, load_validation_config  # noqa: E402


def load_dotenv(path: Path) -> None:
    """Sets variables from .env that are not already set (API keys). Values are never printed."""
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stream", type=Path, required=True)
    parser.add_argument("--kg", type=Path, required=True, help="KG snapshot fixture: M (+ optional seed layer)")
    parser.add_argument("--variant", choices=[v.value for v in Variant], default=Variant.FULL.value)
    parser.add_argument("--cycles", type=int, help="split the stream into N cycles (default: the stream's cycles)")
    mesh = parser.add_argument_group("MeSH release (Module 3 / lexical matching)")
    mesh.add_argument("--mesh", type=Path, help="MeSH JSON (rich format)")
    mesh.add_argument("--mesh-desc-xml", type=Path, help="NLM descriptor XML, e.g. data/mesh/desc2026.xml")
    mesh.add_argument("--mesh-supp-xml", type=Path)
    mesh.add_argument("--mesh-snapshot-id", help="default: mesh-<descriptor stem>[-<SCR stem>] (as run_live.py)")
    align = parser.add_argument_group("Module 3")
    align.add_argument("--align", choices=["live", "stream"], help="default: live with --review-file, else stream")
    align.add_argument("--alignment-policy", type=Path, default=ROOT / "configs" / "alignment_policy.yaml")
    align.add_argument("--llm-cache", type=Path,
                       help="Module 3 / Module 4 agent answers (default: next to the review file / --out)")
    align.add_argument("--max-requests", type=int, default=0,
                       help="model calls allowed on cache misses, Module 3 + Module 4 together (default 0)")
    align.add_argument("--alignment-records", type=Path, help="default: <review file>.alignments.jsonl")
    align.add_argument("--retry-degraded", action="store_true", help="decide DEGRADED mentions again")
    review = parser.add_argument_group("reviewers")
    review.add_argument("--review", choices=["none", "approve-all"], default="none")
    review.add_argument("--review-file", type=Path, help="JSON decision file of the human reviewers (see above)")
    review.add_argument("--review-cycle", action="store_true",
                        help="append one cycle without records: the tasks of the last cycle with records are "
                             "reviewed too, and what is approved is applied in that extra cycle")
    parser.add_argument("--auto-accept-tier", action="append", default=[])
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "validation_policy.yaml",
                        help="Module 5 policy: validation_policy.yaml = lexical judge (baseline, no model call); "
                             "validation_policy.agent.yaml = LLM judge")
    parser.add_argument("--judge-cache", type=Path,
                        help="LLM judge answers (default: next to the review file / --out, else in memory)")
    parser.add_argument("--enrichment-policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--evolution-policy", type=Path, default=ROOT / "configs" / "evolution_policy.yaml")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.review_file and args.review != "none":
        parser.error("--review-file replaces --review; do not combine them")
    if args.mesh and args.mesh_desc_xml:
        parser.error("use --mesh or --mesh-desc-xml, not both")
    return args


def sidecar(args: argparse.Namespace, suffix: str) -> Path | None:
    """Files that belong to the experiment record: next to the review file, else in --out."""
    if args.review_file:
        return args.review_file.with_name(args.review_file.stem + suffix)
    return args.out / suffix.lstrip(".") if args.out else None


def main() -> int:
    args = parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")

    variant = Variant(args.variant)
    stream = load_stream(args.stream)
    validation = load_validation_config(args.policy)
    if args.auto_accept_tier:
        validation = ValidationPolicyConfig.model_validate(
            {**validation.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": args.auto_accept_tier})
    enrichment, evolution = load_policy_config(args.enrichment_policy), load_evolution_config(args.evolution_policy)
    kg_data = json.loads(args.kg.read_text(encoding="utf-8"))

    # ---- MeSH release
    mesh = None
    if args.mesh_desc_xml:
        default_id, release = nlm_release_names(args.mesh_desc_xml, args.mesh_supp_xml)
        mesh = load_nlm_xml(args.mesh_desc_xml, args.mesh_supp_xml,
                            mesh_snapshot_id=args.mesh_snapshot_id or default_id, release_identifier=release)
    elif args.mesh:
        mesh = load_mesh_json(args.mesh)
    if mesh is not None and mesh.snapshot_id != kg_data["mesh_snapshot_id"]:
        print(f"MeSH {mesh.snapshot_id} does not match the KG ({kg_data['mesh_snapshot_id']})")
        return 2
    if "mesh_records" not in kg_data:  # a local layer only (e.g. scripts/import_vietmedkg.py)
        if mesh is None:
            print("--kg has no mesh_records: give the MeSH release (--mesh-desc-xml / --mesh)")
            return 2
        kg_data = with_mesh_records(kg_data, mesh)

    # ---- LLM agents (Module 3, Module 4): one answer cache and one request cap for both.
    cache_path = args.llm_cache or sidecar(args, ".llm_cache.json")
    llm_cache = FileResponseCache(cache_path) if cache_path else InMemoryResponseCache()
    request_ledger = sidecar(args, ".llm_requests.json") or Path("llm_requests.json")

    def model_client(endpoint):
        if args.max_requests > 0:
            return CappedChatClient(chat_client_for(endpoint), max_requests=args.max_requests, ledger_path=request_ledger)
        return CacheOnlyChatClient()

    enrichment_chat = None
    if enrichment.agent is not None:
        try:
            enrichment_chat = model_client(enrichment.agent)
        except RuntimeError as exc:  # missing API key
            print(f"{exc}. Set it, or run with --max-requests 0 (cache only).")
            return 2
        print(f"Module 4 agent: {enrichment.agent.model} ({enrichment.policy_version}, prompt "
              f"{enrichment.agent.prompt_version}) | "
              + (f"model calls on cache miss: up to {args.max_requests} (shared with Module 3)"
                 if args.max_requests > 0 else "cache only"))

    # ---- Module 5 agent (LLM judge, V4): own answer cache, same request cap as Module 3/4.
    judge_chat = judge_cache_path = None
    if validation.judge.kind == "llm":
        try:
            judge_chat = model_client(validation.judge)
        except RuntimeError as exc:  # missing API key
            print(f"{exc}. Set it, or run with --max-requests 0 (cache only).")
            return 2
        judge_cache_path = args.judge_cache or sidecar(args, ".judge_cache.json")
        print(f"Module 5 judge: {validation.judge.model} ({validation.policy_version}, prompt "
              f"{validation.judge.prompt_version}) | cache {judge_cache_path or 'in memory'} | "
              + (f"model calls on cache miss: up to {args.max_requests} (shared with Module 3/4)"
                 if args.max_requests > 0 else "cache only (miss -> ERROR -> PENDING_REVIEW)"))
    judge = build_judge(validation.judge, judge_chat,
                        FileResponseCache(judge_cache_path) if judge_cache_path else InMemoryResponseCache())

    # ---- Module 3
    uses_module3 = variant is not Variant.WO_ALIGNMENT
    mode = args.align or ("live" if args.review_file else "stream")
    aligner = chat = records = None
    alignment_identity: dict = {"mode": "lexical" if not uses_module3 else "stream"}
    if uses_module3 and mode == "live":
        if mesh is None:
            print("--align live needs the MeSH release (--mesh-desc-xml or --mesh): the KG projection has no concept "
                  "structure (docs/live-run.md, step 0)")
            return 2
        config = load_alignment_config(args.alignment_policy)
        adjudicator = None
        if config.adjudication.kind == "llm_agent":
            try:
                chat = model_client(config.adjudication.agent)
            except RuntimeError as exc:  # missing API key
                print(f"{exc}. Set it, or run with --max-requests 0 (cache only).")
                return 2
            adjudicator = build_adjudicator(config, chat_client=chat, cache=llm_cache)
        records = AlignmentRecordStore(args.alignment_records or sidecar(args, ".alignments.jsonl"),
                                       retry_degraded=args.retry_degraded)
        aligner = ServiceAligner(mesh, config=config, adjudicator=adjudicator, records=records)
        alignment_identity = {"mode": "live", "policy_version": config.policy_version,
                              "config_hash": config.config_hash(), "adjudicator": config.adjudication.kind}
        print(f"Module 3 live on G_(t-1): {config.adjudication.kind} ({config.policy_version}) | "
              f"records {records.path or 'in memory'} ({records.loaded} loaded, {records.degraded()} degraded"
              f"{', retried' if args.retry_degraded else ''})"
              + (f" | model calls on cache miss: up to {args.max_requests} (used {chat.used})"
                 if isinstance(chat, CappedChatClient) else " | cache only" if chat else ""))
    elif uses_module3 and args.review_file:
        print("warning: Module 3 results come from the stream file; decisions in the review file do not reach "
              "later alignments (use --align live)")

    # ---- reviewers
    review_file = None
    if args.review_file:
        try:
            review_file = ReviewFile.open(args.review_file, experiment_identity(
                variant=variant.value, stream_path=args.stream, kg_path=args.kg, n_cycles=args.cycles,
                validation_config=validation, enrichment_config=enrichment, evolution_config=evolution,
                mesh_digest=mesh.manifest.source_digest if mesh else None, alignment=alignment_identity,
                final_review_cycle=args.review_cycle))
        except ReviewFileError as exc:
            print(f"review file refused: {exc}")
            return 2
        counts = review_file.counts()
        print(f"review file {args.review_file}: {sum(counts.values())} task(s) recorded {counts}")
    print(f"variant={variant.value} | KG r{kg_data['revision']} | MeSH {kg_data['mesh_snapshot_id']} | "
          f"alignment={alignment_identity['mode']} | review={'file' if review_file else args.review}", end="\n\n")

    seen_stats = {"replayed": 0, "computed": 0}

    def show(report, decided) -> None:
        print(f"cycle {report.cycle}: {json.dumps(report.summary(), ensure_ascii=False)}")
        for d in report.duplicates:
            print(f"  duplicate {d['record_id']} = copy of {d['copy_of']} ({d['reason']})")
        for old, new in report.superseded:
            print(f"  revision  {new} supersedes {old}")
        if aligner is not None:
            new = {k: aligner.stats[k] - seen_stats[k] for k in seen_stats}
            seen_stats.update(aligner.stats)
            types = Counter(a.mapping_type.value for (rid, _), a in report_alignments(report).items())
            print(f"  Module 3 on KG r{report.revision_before}: {new['replayed']} replayed, {new['computed']} decided now"
                  + (f" {dict(types)}" if types else ""))
        for step in report.steps:
            version = f"({step.graph_version[0]},{step.graph_version[1]})" if step.graph_version else "     "
            print(f"  {version} {step.action:<19} {step.outcome:<15} {step.delta or ''} {','.join(step.codes[:3])}")
        if report.blocked:
            print(f"  blocked (waiting for a dependency): {len(report.blocked)}")
        if args.review == "approve-all":
            print(f"  reviewers: {len(decided)} task(s) approved between cycles")
        print()

    runner_ref: list = []

    def report_alignments(report):
        log = runner_ref[0].alignment_log if runner_ref else {}
        return {k: v for k, v in log.items() if k[0] in report.batch}

    def show_point(point) -> None:
        if not point.reviewed:
            print(f"  cycle {point.cycle} (last): replay {point.replay}; {point.open_after} task(s) left pending "
                  "(not accepted; no review after the last cycle)")
            return
        approved = sum(t.decision.value == "APPROVE" for t in point.decided)
        print(f"  cycle {point.cycle}: replay {point.replay}; decisions applied: {approved} approved, "
              f"{len(point.decided) - approved} rejected, {len(point.deferred)} deferred; undecided: {len(point.pending)}")
        for task_id in point.orphaned:
            print(f"    orphaned decision {task_id} (task no longer raised; kept under 'orphaned')")

    try:
        run = run_experiment(
            stream, kg_data, variant, validation_config=validation, enrichment_config=enrichment,
            evolution_config=evolution, review=approve_all if args.review == "approve-all" else None,
            reviewer_id="demo_reviewer", n_cycles=args.cycles, mesh=mesh, aligner=aligner,
            on_cycle=show, review_file=review_file, runner_hook=runner_ref.append,
            enrichment_chat_client=enrichment_chat, enrichment_cache=llm_cache, judge=judge,
            final_review_cycle=args.review_cycle,
        )
    except ReviewFileError as exc:
        print(f"\nreview file refused: {exc}")
        return 2
    finally:
        if review_file is not None:
            review_file.save()
    if isinstance(chat, CacheOnlyChatClient) and chat.misses:
        print(f"alignment agent: {chat.misses} cache miss(es) -> rule verdict + review (DEGRADED; allow model calls "
              "with --max-requests N, then --retry-degraded)")
    if isinstance(enrichment_chat, CacheOnlyChatClient) and enrichment_chat.misses:
        print(f"enrichment agent: {enrichment_chat.misses} cache miss(es) -> rule decision (AGENT_UNAVAILABLE; allow "
              "model calls with --max-requests N on a fresh run)")
    if isinstance(judge_chat, CacheOnlyChatClient) and judge_chat.misses:
        print(f"LLM judge: {judge_chat.misses} cache miss(es) -> verdict ERROR -> PENDING_REVIEW (allow model calls "
              "with --max-requests N)")
    capped = [c for c in (chat, enrichment_chat, judge_chat) if isinstance(c, CappedChatClient)]
    if capped:
        print(f"agent requests used (Module 3 + 4 + 5): {capped[0].used}/{args.max_requests} (ledger {capped[0].path})")
    if run.review_points:
        print("review file:")
    for point in run.review_points:
        show_point(point)
    if run.awaiting_review_after_cycle is not None:
        point = run.review_points[-1]
        print(f"\nawaiting review: {len(point.pending)} task(s) raised up to cycle {point.cycle} have no decision.\n"
              f"  -> fill decision / reviewer / reason in {args.review_file}, then run the same command again.")
        return 3
    runner, metrics, graph, upstream = run.runner, run.metrics, run.runner.graph, run.runner.upstream
    print("metrics:", json.dumps({k: v for k, v in metrics.items() if k != "cycles"}, ensure_ascii=False))
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "reports.json").write_text(json.dumps([asdict(r) for r in runner.reports], ensure_ascii=False,
                                                          indent=2, default=str) + "\n", encoding="utf-8")
        (args.out / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "kg_after.json").write_text(json.dumps(graph.to_fixture(), ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8")
        (args.out / "relations.json").write_text(json.dumps(accepted_relations(graph.state, upstream),
                                                            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
