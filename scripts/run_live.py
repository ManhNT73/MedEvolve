"""Modules 1–6 over cycles on REAL data: the Module 1/2 store + a real NLM MeSH release.

Usage (docs/live-run.md):
  python scripts/run_live.py [--mode replay] [--cycles 2] [--review approve-all] [--out out/live]
  python scripts/run_live.py --mode live --profile configs/extraction/medical-vi-zh-9router.yaml \
      --extraction-runs-per-cycle 1 [--acquire youmed_vi --acquire-mode incremental] --max-requests 10

Each cycle (medevolve/orchestration/pipeline.py):
  1. Module 1   (live + --acquire) one acquisition run per source (ACQ-B0: no model call);
  2. Module 2   (live) inbox -> planned runs; with --extraction-runs-per-cycle N, up to N runnable runs of
                the versions due now are executed; validated responses already in the store are replayed
                for identical requests (0 cost), only misses call the model (per-run budget of the profile);
  3. handoff    a version enters modules 3–6 only when its run is COMPLETED and verified; the others are
                listed as waiting (status + review reasons) and enter a later cycle once complete.
                No partial result is ever handed over (docs/decision-log.md 2026-11-25);
  4. Module 3–6 Module 3 live on G_{t-1} (ServiceAligner), modules 4–6 as in scripts/run_cycles.py; Module 5
                uses the LLM judge of --policy (default configs/validation_policy.agent.yaml, 9router).

Modes — what may cost money:
  replay (default)  no network, no model call: the store is opened read-only (Module 1/2 do not run);
                    the alignment agent / LLM judge answer from their caches only (a miss degrades to
                    the rule verdict + review and is counted). Re-run this as often as you like.
  live              Module 1 fetches (if --acquire), Module 2 may call its model (if
                    --extraction-runs-per-cycle > 0), Module 3/4/5 call their model on a cache miss
                    (cap: --max-requests, shared; --max-judge-requests = a separate judge cap; ledgers in --out).

Without --acquire, the handed-off versions are cut into --cycles cycles by fetch time (chronological
replay). With --acquire, every cycle takes what the store holds after that cycle's Module 1 run.

Outputs (--out): pipeline.json (per cycle: Module 1/2 work, versions entered with their delay, versions
waiting for extraction and why), stream.json (the verified records + extractions + alignments that
entered, with the cycle composition: replay with scripts/run_cycles.py for the ablations), kg_initial.json,
kg_after.json, local_layer.json, alignments.json, reports.json, metrics.json, relations.json,
llm_cache.json / judge_cache.json (answers reused by later runs).

`--review approve-all` stands in for reviewers of PROPOSALS between cycles (demo only, NOT a clinical
judgement). `--review concept-check` (runs without people, decision-log 2026-11-29) has a model check new concepts
(a concept name?), aliases (a name of exactly the target?) and BROADER/NARROWER/RELATED relations (right
direction?) first (medevolve/validation/concept_review.py): wrong -> rejected, unsure -> left open; other
tasks (claims, descriptions, ...) are approved as with approve-all. Neither reviews Module 2 extractions: those are
reviewed with `medevolve.extraction review` (or settled by rule with `on_unresolved: DROP_FAILED`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Transient provider errors (5xx, timeout, connection) are retried after these delays (s); every attempt counts
# towards --max-requests. A 4xx (content filter, quota/rate limit 429) is not retried. (2026-11-30, user: no
# rule fallback because a request failed.)
RETRY_DELAYS = (5.0, 20.0, 60.0, 120.0)
sys.path.insert(0, str(ROOT))

from medevolve.alignment import load_alignment_config  # noqa: E402
from medevolve.alignment.service import build_adjudicator  # noqa: E402
from medevolve.enrichment import load_policy_config  # noqa: E402
from medevolve.evaluation import Variant, accepted_relations, experiment_metrics, make_runner  # noqa: E402
from medevolve.evaluation.kg_diff import change_log  # noqa: E402
from medevolve.evolution import load_evolution_config  # noqa: E402
from medevolve.llm import (  # noqa: E402
    CacheOnlyChatClient,
    CappedChatClient,
    ExchangeChatClient,
    FileResponseCache,
    chat_client_for,
)
from medevolve.mesh import kg_mesh_records, load_nlm_xml, nlm_release_names, with_mesh_records  # noqa: E402
from medevolve.orchestration import PrecomputedExtractor, ServiceAligner, approve_all  # noqa: E402
from medevolve.persistence.alignment_records import AlignmentRecordStore  # noqa: E402
from medevolve.validation.concept_review import ConceptCheckReviewer, label_resolver  # noqa: E402
from medevolve.orchestration.live import ModuleStore, stream_to_json  # noqa: E402
from medevolve.orchestration.pipeline import CyclePipeline  # noqa: E402
from medevolve.orchestration.stream import RecordStream  # noqa: E402
from medevolve.validation import ValidationPolicyConfig, build_judge, load_validation_config  # noqa: E402

ACQ_VARIANTS = ["ACQ-B0", "ACQ-B1", "ACQ-Full"]
EXT_VARIANTS = ["EXT-B1-DIRECT", "EXT-B2-FIXED", "EXT-FULL"]


def load_dotenv(path: Path) -> None:
    """Sets variables from .env that are not already set (e.g. NINEROUTER_KEY). Values are never printed."""
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--config", type=Path, default=Path("configs/experiment.yaml"), help="Module 1/2 storage config")
    parser.add_argument("--profile", type=Path, default=Path("configs/extraction/medical-vi-zh-v1.yaml"),
                        help="Module 2 profile (verification, and the model of new runs in live mode)")
    parser.add_argument("--source", action="append", help="only versions of this source (repeatable)")
    parser.add_argument("--fetched-after", metavar="ISO",
                        help="only versions fetched at/after this time (UTC ISO, e.g. 2026-11-25T00:00:00+00:00): "
                             "older versions are neither extracted nor handed off")
    parser.add_argument("--only-version", action="append", metavar="DV",
                        help="only this document version (repeatable), e.g. one article before the rest")
    parser.add_argument("--exclude-version", action="append", default=[], metavar="DV",
                        help="skip this document version (repeatable), e.g. the article a previous run (--kg) already added")
    parser.add_argument("--extraction-variant", action="append", choices=EXT_VARIANTS,
                        help="only extraction runs of this variant (repeatable; default: any)")
    # Module 1 / Module 2 work (live mode)
    parser.add_argument("--acquire", action="append", default=[], metavar="SOURCE",
                        help="live: run Module 1 for this source at the start of every cycle (repeatable)")
    parser.add_argument("--acquire-mode", choices=["bootstrap", "incremental", "refresh", "archive"], default="incremental")
    parser.add_argument("--acquire-variant", choices=ACQ_VARIANTS, default="ACQ-B0",
                        help="ACQ-B0 makes no model call; the others use Module 1's LLM controller")
    parser.add_argument("--intake-variant", choices=EXT_VARIANTS, default="EXT-FULL", help="variant of runs planned by the inbox")
    parser.add_argument("--extraction-runs-per-cycle", type=int, default=0,
                        help="live: execute up to N runnable Module 2 runs per cycle (0 = Module 2 makes no model call)")
    parser.add_argument("--no-response-reuse", action="store_true",
                        help="Module 2 runs are independent replicates (never replay stored responses)")
    # MeSH, G_0 and policies
    parser.add_argument("--mesh-desc-xml", type=Path, default=Path("data/mesh/desc2026.xml"))
    parser.add_argument("--mesh-supp-xml", type=Path, default=Path("data/mesh/supp2026.xml"),
                        help="Supplementary Concept Records (default: data/mesh/supp2026.xml; ~1 min, ~5 GB RAM)")
    parser.add_argument("--no-mesh-supp", action="store_true",
                        help="descriptors only (the snapshot of runs made before SCRs were loaded)")
    parser.add_argument("--mesh-snapshot-id",
                        help="default: mesh-<descriptor stem>[-<SCR stem>], e.g. mesh-desc2026-supp2026")
    parser.add_argument("--kg", type=Path, help="start from this KG fixture (e.g. a previous kg_after.json)")
    parser.add_argument("--alignment-policy", type=Path, default=ROOT / "configs" / "alignment_policy.yaml")
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "validation_policy.agent.yaml",
                        help="Module 5 policy (default: LLM judge via 9router; configs/validation_policy.yaml = "
                             "lexical judge baseline, no model call)")
    parser.add_argument("--enrichment-policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--evolution-policy", type=Path, default=ROOT / "configs" / "evolution_policy.yaml")
    parser.add_argument("--cycles", type=int, default=1)
    parser.add_argument("--review", choices=["none", "approve-all", "concept-check"], default="none",
                        help="reviewers of PROPOSALS between cycles (no human): approve-all = approve every task; "
                             "concept-check = a model checks new concepts, aliases and concept relations (right -> "
                             "approve, wrong -> reject, unsure -> left open) and other tasks are approved; uses the Module 4 agent's "
                             "model, cache and request cap (needs an enrichment policy with `agent`)")
    parser.add_argument("--review-cycles", type=int, default=1,
                        help="with --review: cycles without Module 1/2 work after the last one, so approved proposals "
                             "(and those an applied CREATE unblocks) are applied")
    parser.add_argument("--auto-accept-tier", action="append", default=[])
    # outputs, caches, caps
    parser.add_argument("--out", type=Path, default=Path("out/live"))
    parser.add_argument("--llm-cache", type=Path,
                        help="Module 3 / Module 4 agent answers (default: <out>/llm_cache.json)")
    parser.add_argument("--judge-cache", type=Path, help="LLM judge answers (default: <out>/judge_cache.json)")
    parser.add_argument("--exchange", type=Path,
                        help="live: the alignment agent answers through files in this directory (e.g. a Claude Code "
                             "sub-agent running scripts/exchange_wait.py); each call waits for its answer")
    parser.add_argument("--max-requests", type=int,
                        help="live: cap on agent requests (Module 3 + 4, and the Module 5 judge unless "
                             "--max-judge-requests), shared across runs (ledger <out>/llm_requests.json)")
    parser.add_argument("--workers", type=int, default=1,
                        help="parallel model requests: Module 3 mentions of one document, and the Module 5 judge "
                             "answers of a cycle (fetched before the sequential validation); decisions do not change")
    parser.add_argument("--alignment-records", type=Path,
                        help="Module 3 decisions, appended per mention as they are made (JSONL, namespaced by the "
                             "content of the graph read; default: <out>/alignments.jsonl): a rerun on the same graph "
                             "replays them instead of aligning again")
    parser.add_argument("--allow-rule-fallback", action="store_true",
                        help="live: let a Module 3 mention whose model request failed keep the rule verdict "
                             "(DEGRADED). Default: such a run stops (a refused input gets no alignment instead)")
    parser.add_argument("--retry-degraded", action="store_true",
                        help="with --alignment-records: decide again the mentions recorded DEGRADED (provider error, cap)")
    parser.add_argument("--max-judge-requests", type=int,
                        help="live: separate cap on LLM-judge requests, shared across runs (ledger <out>/judge_requests.json)")
    args = parser.parse_args()
    if args.mode == "replay" and (args.acquire or args.extraction_runs_per_cycle or args.exchange):
        parser.error("--acquire / --extraction-runs-per-cycle / --exchange need --mode live")
    return args


def main() -> int:
    args = parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    live = args.mode == "live"

    # ---- Module 1/2 store (read-only in replay)
    store = ModuleStore.open(args.config, args.profile, writable=live,
                             source_ids=set(args.source) if args.source else None,
                             variants=set(args.extraction_variant) if args.extraction_variant else None,
                             fetched_after=args.fetched_after,
                             version_ids=set(args.only_version) if args.only_version else None,
                             exclude_version_ids=set(args.exclude_version))
    try:
        return _run(args, store, live)
    finally:
        store.close()


def _run(args, store: ModuleStore, live: bool) -> int:
    view = store.view()
    print(f"[{args.mode}] Module 1/2 store {store.experiment.state_db}: {len(view.ready) + len(view.waiting)} "
          f"document version(s), {len(view.ready)} with a verified complete extraction, {len(view.waiting)} waiting")
    for s in view.skipped:
        print(f"  VERIFY FAILED {s['extraction_run_id']}: {s['reason']}")

    # ---- MeSH release + G_0
    if not args.mesh_desc_xml.exists():
        print(f"\nMeSH XML not found: {args.mesh_desc_xml} (docs/live-run.md, step 0)")
        return 1
    supp_xml = None if args.no_mesh_supp else args.mesh_supp_xml
    if supp_xml is not None and not supp_xml.exists():
        print(f"\nMeSH SCR XML not found: {supp_xml} (docs/live-run.md, step 0; --no-mesh-supp = descriptors only)")
        return 1
    default_id, release = nlm_release_names(args.mesh_desc_xml, supp_xml)
    t0 = time.time()
    mesh = load_nlm_xml(args.mesh_desc_xml, supp_xml, mesh_snapshot_id=args.mesh_snapshot_id or default_id,
                        release_identifier=release)
    kinds = Counter(r.record_type.value for r in mesh.records())
    print(f"MeSH {mesh.snapshot_id}: {len(mesh)} records ({', '.join(f'{n} {k}' for k, n in sorted(kinds.items()))}), "
          f"digest {mesh.manifest.source_digest[:12]} ({time.time() - t0:.0f}s)")
    if args.kg:
        kg_data = json.loads(args.kg.read_text(encoding="utf-8"))
        if kg_data["mesh_snapshot_id"] != mesh.snapshot_id:
            print(f"--kg is pinned to {kg_data['mesh_snapshot_id']}, not {mesh.snapshot_id}"
                  + (" (a KG built before SCRs were loaded: add --no-mesh-supp)" if supp_xml else ""))
            return 1
        if "mesh_records" not in kg_data:  # a local layer only (e.g. scripts/import_vietmedkg.py)
            print(f"--kg has no mesh_records: G_0 = projection of {release} + its local layer")
            kg_data = with_mesh_records(kg_data, mesh)
    else:
        kg_data = {"_note": f"G_0 = projection of {release}; no local layer yet.",
                   "revision": 1, "mesh_snapshot_id": mesh.snapshot_id, "mesh_records": kg_mesh_records(mesh),
                   "local_concepts": [], "lexical_terms": [], "descriptions": [], "claims": []}

    # ---- Module 3 / Module 5 models: cache first; replay = cache only
    args.out.mkdir(parents=True, exist_ok=True)
    alignment_config = load_alignment_config(args.alignment_policy)
    enrichment_config = load_policy_config(args.enrichment_policy)
    # One answer cache and one request ledger (cap) for the Module 3 and Module 4 agents.
    llm_cache = FileResponseCache(args.llm_cache or args.out / "llm_cache.json")

    def agent_client(endpoint):
        if not live:
            return CacheOnlyChatClient()
        if args.exchange:
            return ExchangeChatClient(args.exchange, max_answers=args.max_requests or 10**6, wait_seconds=900,
                                      responder=f"exchange:{endpoint.model}")
        inner = chat_client_for(endpoint)
        if args.max_requests is None:
            return inner
        return CappedChatClient(inner, max_requests=args.max_requests, ledger_path=args.out / "llm_requests.json",
                                retry_delays=RETRY_DELAYS)

    adjudicator = client = enrichment_client = None
    if alignment_config.adjudication.kind == "llm_agent":
        try:
            client = agent_client(alignment_config.adjudication.agent)
            if isinstance(client, CappedChatClient):
                print(f"agent requests used before this run: {client.used}/{args.max_requests}")
            adjudicator = build_adjudicator(alignment_config, chat_client=client, cache=llm_cache)
        except RuntimeError as exc:  # missing API key
            print(f"\n{exc}. Set it, or use --alignment-policy configs/alignment_policy.yaml (rule baseline).")
            return 1
    if enrichment_config.agent is not None:
        try:
            enrichment_client = agent_client(enrichment_config.agent)
        except RuntimeError as exc:  # missing API key
            print(f"\n{exc}. Set it, or use --enrichment-policy configs/enrichment_policy.yaml (rule baseline).")
            return 1
    if args.review == "concept-check" and enrichment_client is None:
        print("\n--review concept-check uses the Module 4 agent's model: give an --enrichment-policy with an `agent` section.")
        return 1
    validation = load_validation_config(args.policy)
    if args.auto_accept_tier:
        validation = ValidationPolicyConfig.model_validate(
            {**validation.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": args.auto_accept_tier})
    # Module 5 agent (LLM judge, V4): its own answer cache; the request cap is shared with Module 3/4
    # (--max-requests, one ledger) unless --max-judge-requests gives it a separate one.
    judge = judge_client = None
    if validation.judge.kind != "lexical":
        try:
            if live and args.max_judge_requests is not None and not args.exchange:
                judge_client = CappedChatClient(chat_client_for(validation.judge), max_requests=args.max_judge_requests,
                                                ledger_path=args.out / "judge_requests.json", retry_delays=RETRY_DELAYS)
            else:
                judge_client = agent_client(validation.judge)
        except RuntimeError as exc:  # missing API key
            print(f"\n{exc}. Set it, or use --policy configs/validation_policy.yaml (lexical judge, no model call).")
            return 1
        judge = build_judge(validation.judge, judge_client, FileResponseCache(args.judge_cache or args.out / "judge_cache.json"))

    # ---- Module 2 backend (live, only when runs may be executed)
    backend = None
    if live and args.extraction_runs_per_cycle > 0:
        from medevolve.extraction.cli import _backend

        backend = _backend(store.profile)
    print(f"alignment: {alignment_config.adjudication.kind} ({alignment_config.policy_version}) | enrichment: "
          f"{'agent ' + enrichment_config.agent.model if enrichment_config.agent else 'rules'} "
          f"({enrichment_config.policy_version}) | judge: "
          f"{'llm ' + str(validation.judge.model) if validation.judge.kind == 'llm' else 'lexical'} "
          f"({validation.policy_version}) | auto-accept: {validation.enable_auto_accept} | review: {args.review} | "
          f"cycles: {args.cycles} | M1: {', '.join(args.acquire) or 'off'} | M2 runs/cycle: "
          f"{args.extraction_runs_per_cycle if live else 0}"
          f"{' (stored responses replayed first)' if backend is not None and not args.no_response_reuse else ''}\n")

    # ---- cycles
    aligned: dict[str, list] = {}
    alignment_records = AlignmentRecordStore(args.alignment_records or args.out / "alignments.jsonl",
                                             retry_degraded=args.retry_degraded)
    print(f"Module 3 records: {alignment_records.path} ({alignment_records.loaded} loaded, "
          f"{alignment_records.degraded()} degraded{', retried' if args.retry_degraded else ''})")
    service_aligner = ServiceAligner(mesh, config=alignment_config, adjudicator=adjudicator, records=alignment_records,
                                     max_workers=args.workers)

    refused: list[dict] = []  # mentions the provider refused to see (4xx, e.g. a content filter)

    def live_aligner(extraction, record, kg):
        t = time.time()
        results = service_aligner(extraction, record, kg)
        degraded = [r for r in results if r.alignment_status.value == "DEGRADED"]
        print(f"  [Module 3] {record.record_id}: {len(results)} mention(s) aligned on KG r{kg.revision} "
              f"({time.time() - t:.0f}s; {len(degraded)} DEGRADED; {service_aligner.stats['replayed']} replayed / "
              f"{service_aligner.stats['computed']} computed so far)", flush=True)
        if live and degraded and not args.allow_rule_fallback:
            # 2026-11-30 (user): no rule verdict because a request failed. A refusal of the input (4xx other
            # than 408/429) gives the same answer every time: that mention gets no alignment (nothing reaches
            # Module 4). Anything else (call budget, request cap, provider still failing after the retries)
            # stops the run; the decisions so far are in --alignment-records, so a rerun with a higher cap
            # and --retry-degraded asks only those mentions again.
            def is_refusal(r) -> bool:
                codes = [c for c in r.reason_codes if c.startswith("AGENT_PROVIDER_ERROR:HTTPStatusError:")]
                return bool(codes) and all(c.rsplit(":", 1)[1].startswith("4") and c.rsplit(":", 1)[1] not in ("408", "429")
                                           for c in codes)
            other = [r for r in degraded if not is_refusal(r)]
            if other:
                print(f"\nSTOPPED: {len(other)} mention(s) of {record.record_id} would get a rule verdict "
                      f"({sorted({c for r in other for c in r.reason_codes if c.startswith('AGENT_')})}). Raise the "
                      f"cap (policy max_model_calls_per_batch / --max-requests) and rerun with --retry-degraded.",
                      flush=True)
                raise SystemExit(4)
            for r in degraded:
                refused.append({"document_version_id": record.record_id, "mention_id": r.mention_id,
                                "reason_codes": list(r.reason_codes)})
                print(f"  [Module 3] {record.record_id}: mention {r.mention_id} refused by the provider "
                      f"-> no alignment", flush=True)
            (args.out / "alignment_refused.json").write_text(json.dumps(refused, indent=2), encoding="utf-8")
            results = [r for r in results if r.alignment_status.value != "DEGRADED"]
        aligned[record.record_id] = results
        return results

    runner = make_runner(
        kg_data, Variant.FULL, validation_config=validation, extractor=PrecomputedExtractor([]), aligner=live_aligner,
        enrichment_config=enrichment_config,
        evolution_config=load_evolution_config(args.evolution_policy), mesh=mesh, judge=judge,
        enrichment_chat_client=enrichment_client, enrichment_cache=llm_cache, judge_workers=args.workers,
    )
    runner.progress = lambda line: print(f"  {line} ({time.strftime('%H:%M:%S')})", flush=True)
    pipeline = CyclePipeline(
        store, runner, acquire_sources=args.acquire if live else [], acquire_mode=args.acquire_mode,
        acquire_variant=args.acquire_variant, extraction_backend=backend,
        extraction_runs_per_cycle=args.extraction_runs_per_cycle if live else 0, intake_variant=args.intake_variant,
        reuse_responses=not args.no_response_reuse,
    )

    def show(cycle, decided) -> None:
        report = cycle.report
        print(f"cycle {cycle.cycle}: {json.dumps(cycle.summary(), ensure_ascii=False)}")
        for a in cycle.acquisition:
            print(f"  [Module 1] {a['source_id']}: {a['status']} {a.get('error_code', '')}"
                  f"{'' if 'error_code' in a else ' versions observed ' + str(a['document_versions_observed'])}")
        if cycle.intake.get("accepted_run_ids"):
            print(f"  [Module 2] inbox: {len(cycle.intake['accepted_run_ids'])} run(s) planned")
        for r in cycle.extraction:
            print(f"  [Module 2] {r['extraction_run_id']} ({r['document_version_id']}): {r['status']}, "
                  f"{r.get('calls', 0)} call(s), {r.get('reused_calls', 0)} replayed")
        for e in cycle.entered:
            late = f", {e['delay_cycles']} cycle(s) late" if e["delay_cycles"] else ""
            print(f"  enters     {e['document_version_id']} (run {e['extraction_run_id']}{late})")
        for w in cycle.waiting:
            units = f", {w.unresolved_units} unit(s) unresolved" if w.unresolved_units else ""
            print(f"  waiting    {w.document_version_id}: {w.status}{units} {' '.join(w.reasons[:4])}")
        for o in cycle.obsolete:
            print(f"  obsolete   {o['document_version_id']}: {o['reason']}")
        for d in report.duplicates:
            print(f"  duplicate  {d['record_id']} = copy of {d['copy_of']} ({d['reason']})")
        for old, new in report.superseded:
            print(f"  revision   {new} supersedes {old}")
        for record_id, problems in report.refused_extractions.items():
            print(f"  refused    {record_id}: {problems[:3]}")
        types = Counter(a.mapping_type.value for rid in report.batch for a in aligned.get(rid, []))
        if types:
            print(f"  Module 3: {dict(types)}")
        for step in report.steps:
            version = f"({step.graph_version[0]},{step.graph_version[1]})" if step.graph_version else "     "
            print(f"  {version} {step.action:<19} {step.outcome:<15} {step.delta or ''} {','.join(step.codes[:3])}")
        if report.blocked:
            print(f"  blocked (waiting for a dependency): {len(report.blocked)}")
        if args.review == "approve-all":
            print(f"  reviewers: {len(decided)} proposal task(s) approved between cycles")
        elif args.review == "concept-check":
            print(f"  reviewers (concept check): {len(decided)} task(s) decided between cycles, totals {review_policy.stats} "
                  f"{review_policy.by_kind}")
        print()

    review_policy, reviewer_id = None, "demo_reviewer"
    if args.review == "approve-all":
        review_policy = approve_all
    elif args.review == "concept-check":
        review_policy = ConceptCheckReviewer(enrichment_client, enrichment_config.agent, cache=llm_cache, upstream=runner.upstream,
                                             label_of=label_resolver(runner.graph, mesh, runner.ledger))
        reviewer_id = "concept-check-agent"
    t0 = time.time()
    pipeline.run(args.cycles, review=review_policy, reviewer_id=reviewer_id,
                 extra_review_cycle=args.review_cycles if args.review != "none" else 0, on_cycle=show)
    print(f"cycles done in {time.time() - t0:.0f}s")
    metrics = experiment_metrics(runner, Variant.FULL)
    print("metrics:", json.dumps({k: v for k, v in metrics.items() if k != "cycles"}, ensure_ascii=False))
    if isinstance(client, CacheOnlyChatClient) and client.misses:
        print(f"alignment agent: {client.misses} cache miss(es) in replay -> rule verdict + review (run --mode live to ask the model)")
    if isinstance(judge_client, CacheOnlyChatClient) and judge_client.misses:
        print(f"LLM judge: {judge_client.misses} cache miss(es) in replay -> verdict ERROR -> PENDING_REVIEW "
              "(run --mode live to ask the model)")
    if isinstance(client, ExchangeChatClient):
        print(f"alignment agent answers (file exchange): {len(client.answered())}/{args.max_requests or '-'}")
    if isinstance(enrichment_client, CacheOnlyChatClient) and enrichment_client.misses:
        print(f"enrichment agent: {enrichment_client.misses} cache miss(es) in replay -> rule decision (AGENT_UNAVAILABLE)")
    shared = [c for c in (client, enrichment_client, judge_client)
              if isinstance(c, CappedChatClient) and c.path == args.out / "llm_requests.json"]
    if shared:
        print(f"agent requests used (Module 3 + 4 + 5): {shared[0].used}/{args.max_requests} (ledger {shared[0].path})")
    if isinstance(judge_client, CappedChatClient) and judge_client not in shared:
        print(f"LLM judge requests used: {judge_client.used}/{args.max_judge_requests} (ledger {judge_client.path})")
    if backend is not None:
        backend.close()

    # ---- outputs
    out, graph = args.out, runner.graph
    entered = [vid for c in pipeline.reports for vid in (e["document_version_id"] for e in c.entered)]
    stream = RecordStream(
        mesh_snapshot_id=mesh.snapshot_id, sources=[runner.upstream.get_source(s) for s in
                                                    sorted({pipeline.records[v].source_id for v in entered})],
        records=[pipeline.records[v] for v in entered], extractions=[pipeline.extractions[v] for v in entered],
        alignments={}, cycle_ids=[[e["document_version_id"] for e in c.entered] for c in pipeline.reports],
    )
    mentions = {(e.document_version_id, m.mention_id): m for e in stream.extractions for m in e.mentions}
    run_of = {e.document_version_id: e.extraction_run_id for e in stream.extractions}
    rows = []
    for (record_id, mention_id), a in sorted(runner.alignment_log.items()):
        stream.alignments.setdefault(run_of[record_id], []).append(a)
        m = mentions.get((record_id, mention_id))
        target = mesh.get(a.selected_target_uri) if a.selected_target_uri else None
        rows.append({
            "document_version_id": record_id, "mention_id": mention_id,
            "surface": m.surface if m else None, "entity_type": m.entity_type if m else None,
            "mapping_type": a.mapping_type.value, "target": a.selected_target_uri,
            "target_label": target.preferred_label if target else None,
            "status": a.alignment_status.value, "requires_review": a.requires_review,
            "reason_codes": a.reason_codes,
            "top_candidates": [f"{c.target_uri} {c.label or ''} [{c.semantic_relation.value}]" for c in a.candidates[:3]],
        })
    _write(out / "pipeline.json", {"mode": args.mode, "cycles": [c.to_json() for c in pipeline.reports]})
    _write(out / "stream.json", stream_to_json(stream, note=(
        f"Live pipeline ({args.mode}): verified complete Module 2 results only, in the cycle they entered; "
        f"alignments computed by Module 3 on {mesh.snapshot_id} with {alignment_config.policy_version}. "
        "Not expert-verified; no gold labels.")))
    _write(out / "kg_initial.json", kg_data)
    _write(out / "local_layer_initial.json", {k: v for k, v in kg_data.items() if k != "mesh_records"})
    after = graph.to_fixture()
    _write(out / "kg_after.json", after)
    _write(out / "local_layer.json", {k: v for k, v in after.items() if k != "mesh_records"})
    _write(out / "alignments.json", rows)
    _write(out / "reports.json", [asdict(r) for r in runner.reports])
    _write(out / "metrics.json", metrics)
    _write(out / "relations.json", accepted_relations(graph.state, runner.upstream))
    _write(out / "kg_changes.json", change_log(graph, runner.upstream))  # scripts/diff_kg.py
    waiting = pipeline.reports[-1].waiting if pipeline.reports else []
    print(f"\nentered modules 3–6: {len(entered)} version(s); still waiting for extraction: {len(waiting)}"
          + "".join(f"\n  {w.document_version_id} {w.status} ({w.extraction_run_id or 'no run'})" for w in waiting))
    if waiting:
        print("  -> review them (python -m medevolve.extraction serve | review --task ...) and run again: they enter "
              "the next cycle once COMPLETED.")
    print(f"mapping types: {dict(Counter(r['mapping_type'] for r in rows))}, "
          f"review: {sum(r['requires_review'] for r in rows)}/{len(rows)}")
    print(f"wrote {out}/ (pipeline.json, stream.json, kg_initial.json, kg_after.json, local_layer_initial.json, "
          "local_layer.json, alignments.json, reports.json, "
          "metrics.json, relations.json, kg_changes.json)")
    return 0 if entered else 1


if __name__ == "__main__":
    raise SystemExit(main())
