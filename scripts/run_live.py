"""Run modules 3–6 over cycles on REAL data: what Module 1/2 persisted + a real NLM MeSH release.

Prerequisites (see docs/live-run.md):
  1. Module 1 acquired documents   python -m medevolve.ingestion run --source youmed_vi --mode bootstrap
  2. Module 2 extracted them        python -m medevolve.extraction run --document-version DV_ID --variant EXT-FULL
  3. MeSH release XML               data/mesh/desc2026.xml (https://nlmpubs.nlm.nih.gov/projects/mesh/MESH_FILES/xmlmesh/)

Usage:
  python scripts/run_live.py [--alignment-policy configs/alignment_policy.live.yaml] \
      [--cycles 2] [--review approve-all] [--out out/live]

What happens:
  - every COMPLETED extraction run is re-verified (`medevolve.extraction verify`) and becomes one
    record (normalized text + ExtractionResult 2.0); runs that fail verification are skipped and listed;
  - G_0 = projection of the MeSH release (no local layer), or --kg to continue from a previous kg_after.json;
  - records are replayed in acquisition order over --cycles cycles; Module 3 runs LIVE on G_{t-1} at
    every cycle (`ServiceAligner`), so local concepts accepted earlier become candidates later;
  - modules 4–6 as in scripts/run_cycles.py (variant FULL).

Outputs (--out): stream.json (records + extractions + the alignments computed here: replay it with
scripts/run_cycles.py, also for the wo_alignment / wo_validation variants, without model calls),
kg_initial.json, kg_after.json, local_layer.json (only what MedEvolve added), alignments.json
(one row per mention), reports.json, metrics.json, relations.json.
LLM answers of the alignment agent are cached in --llm-cache, so re-running costs nothing.

`--review approve-all` stands in for reviewers between cycles (demo only, NOT a clinical judgement).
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
sys.path.insert(0, str(ROOT))

from medevolve.alignment import load_alignment_config  # noqa: E402
from medevolve.alignment.service import build_adjudicator, build_chat_client  # noqa: E402
from medevolve.enrichment import load_policy_config  # noqa: E402
from medevolve.evaluation import Variant, accepted_relations, run_experiment  # noqa: E402
from medevolve.evolution import load_evolution_config  # noqa: E402
from medevolve.llm import CappedChatClient, ExchangeChatClient, FileResponseCache  # noqa: E402
from medevolve.mesh import kg_mesh_records, load_nlm_xml  # noqa: E402
from medevolve.orchestration import ServiceAligner, approve_all  # noqa: E402
from medevolve.orchestration.live import stream_from_extraction_store, stream_to_json  # noqa: E402
from medevolve.orchestration.stream import load_stream  # noqa: E402
from medevolve.validation import ValidationPolicyConfig, load_validation_config  # noqa: E402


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("configs/experiment.yaml"), help="Module 1/2 storage config")
    parser.add_argument("--profile", type=Path, default=Path("configs/extraction/medical-vi-zh-v1.yaml"))
    parser.add_argument("--stream", type=Path, help="read records + extractions from this stream JSON instead of the "
                        "Module 1/2 store (e.g. a labelled partial demo); every evidence span is re-checked against the text")
    parser.add_argument("--source", action="append", help="only records of this source (repeatable)")
    parser.add_argument("--extraction-variant", action="append", choices=["EXT-B1-DIRECT", "EXT-B2-FIXED", "EXT-FULL"],
                        help="only extraction runs of this variant (repeatable; default: any)")
    parser.add_argument("--mesh-desc-xml", type=Path, default=Path("data/mesh/desc2026.xml"))
    parser.add_argument("--mesh-supp-xml", type=Path)
    parser.add_argument("--mesh-snapshot-id", help="default: mesh-<descriptor file stem>")
    parser.add_argument("--kg", type=Path, help="start from this KG fixture (e.g. a previous kg_after.json)")
    parser.add_argument("--alignment-policy", type=Path, default=ROOT / "configs" / "alignment_policy.yaml")
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "validation_policy.yaml")
    parser.add_argument("--enrichment-policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--evolution-policy", type=Path, default=ROOT / "configs" / "evolution_policy.yaml")
    parser.add_argument("--cycles", type=int, default=1, help="split the records (by fetch time) into N cycles")
    parser.add_argument("--review", choices=["none", "approve-all"], default="none")
    parser.add_argument("--auto-accept-tier", action="append", default=[])
    parser.add_argument("--out", type=Path, default=Path("out/live"))
    parser.add_argument("--llm-cache", type=Path, help="default: <out>/llm_cache.json")
    parser.add_argument("--exchange", type=Path,
                        help="the alignment agent answers through files in this directory (e.g. a Claude Code sub-agent "
                             "running scripts/exchange_wait.py); each call waits for its answer")
    parser.add_argument("--max-requests", type=int,
                        help="cap on alignment-agent requests, shared across runs (ledger <out>/llm_requests.json); "
                             "a slot is taken before each request, failed ones included. Default: no cap")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")

    # ---- Module 1/2 store -> records
    mesh_id = args.mesh_snapshot_id or f"mesh-{args.mesh_desc_xml.stem}"
    if args.stream:
        stream = load_stream(args.stream)
        stream.mesh_snapshot_id = mesh_id
        texts = {r.record_id: r.text for r in stream.records}
        for extraction in stream.extractions:
            for span in extraction.evidence_spans:
                if texts[extraction.document_version_id][span.start_char:span.end_char] != span.quote:
                    print(f"evidence span {span.evidence_id} does not match the record text")
                    return 1
        notes = sorted({n for e in stream.extractions for n in e.uncertainty_notes})
        print(f"stream {args.stream}: {len(stream.records)} record(s), {len(stream.extractions)} extraction(s)"
              + "".join(f"\n  NOTE {n}" for n in notes))
        return _run(args, stream, mesh_id)
    stream, read = stream_from_extraction_store(
        experiment_config=args.config, extraction_profile=args.profile, mesh_snapshot_id=mesh_id,
        source_ids=set(args.source) if args.source else None,
        variants=set(args.extraction_variant) if args.extraction_variant else None,
    )
    print(f"Module 2 store: {len(read.used)} verified extraction run(s) used, {len(read.skipped)} skipped, "
          f"not completed: {read.not_completed or '-'}")
    for u in read.used:
        print(f"  {u['document_version_id']}  {u['variant']:<13} {u['url']}")
    for s in read.skipped:
        print(f"  SKIPPED {s['extraction_run_id']}: {s['reason']}")
    if not stream.records:
        print("\nNo completed, verified extraction to run on. Run Module 2 first (docs/live-run.md, step 3).")
        return 1
    return _run(args, stream, mesh_id)


def _run(args, stream, mesh_id) -> int:
    for src in stream.sources:
        print(f"  source {src.source_id}: trust_tier={src.trust_tier} approved={src.approved}")

    # ---- MeSH release + G_0
    if not args.mesh_desc_xml.exists():
        print(f"\nMeSH XML not found: {args.mesh_desc_xml} (docs/live-run.md, step 0)")
        return 1
    t0 = time.time()
    mesh = load_nlm_xml(args.mesh_desc_xml, args.mesh_supp_xml, mesh_snapshot_id=mesh_id,
                        release_identifier=args.mesh_desc_xml.name)
    print(f"\nMeSH {mesh.snapshot_id}: {len(mesh)} records, digest {mesh.manifest.source_digest[:12]} "
          f"({time.time() - t0:.0f}s)")
    if args.kg:
        kg_data = json.loads(args.kg.read_text(encoding="utf-8"))
        if kg_data["mesh_snapshot_id"] != mesh.snapshot_id:
            print(f"--kg is pinned to {kg_data['mesh_snapshot_id']}, not {mesh.snapshot_id}")
            return 1
    else:
        kg_data = {"_note": f"G_0 = projection of {args.mesh_desc_xml.name}; no local layer yet.",
                   "revision": 1, "mesh_snapshot_id": mesh.snapshot_id, "mesh_records": kg_mesh_records(mesh),
                   "local_concepts": [], "lexical_terms": [], "descriptions": [], "claims": []}

    # ---- policies
    alignment_config = load_alignment_config(args.alignment_policy)
    adjudicator = client = None
    cache_path = args.llm_cache or args.out / "llm_cache.json"
    if alignment_config.adjudication.kind == "llm_agent":
        try:
            if args.exchange:
                client = ExchangeChatClient(args.exchange, max_answers=args.max_requests or 10**6, wait_seconds=900,
                                            responder=f"exchange:{alignment_config.adjudication.agent.model}")
            else:
                client = build_chat_client(alignment_config.adjudication.agent)
            if args.max_requests is not None and not args.exchange:
                args.out.mkdir(parents=True, exist_ok=True)
                client = CappedChatClient(client, max_requests=args.max_requests, ledger_path=args.out / "llm_requests.json")
                print(f"alignment agent requests used before this run: {client.used}/{args.max_requests}")
            adjudicator = build_adjudicator(alignment_config, chat_client=client, cache=FileResponseCache(cache_path))
        except RuntimeError as exc:  # missing OPENROUTER_API_KEY
            print(f"\n{exc}. Set it, or use --alignment-policy configs/alignment_policy.yaml (rule baseline).")
            return 1
    validation = load_validation_config(args.policy)
    if args.auto_accept_tier:
        validation = ValidationPolicyConfig.model_validate(
            {**validation.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": args.auto_accept_tier})
    aligner = ServiceAligner(mesh, config=alignment_config, adjudicator=adjudicator)
    print(f"alignment: {alignment_config.adjudication.kind} ({alignment_config.policy_version}"
          f"{', model ' + str(alignment_config.adjudication.agent.model) if adjudicator else ''}) | "
          f"judge: {validation.judge.kind} | auto-accept: {validation.enable_auto_accept} | review: {args.review} | "
          f"cycles: {args.cycles}\n")

    mentions = {(e.document_version_id, m.mention_id): m for e in stream.extractions for m in e.mentions}

    def show(report, decided) -> None:
        print(f"cycle {report.cycle}: {json.dumps(report.summary(), ensure_ascii=False)}")
        for d in report.duplicates:
            print(f"  duplicate {d['record_id']} = copy of {d['copy_of']} ({d['reason']})")
        for old, new in report.superseded:
            print(f"  revision  {new} supersedes {old}")
        for problem in report.refused_extractions:
            print(f"  refused extraction: {problem}")
        types = Counter(a.mapping_type.value for rid in report.batch for a in aligned.get(rid, []))
        print(f"  Module 3: {dict(types)}")
        for step in report.steps:
            version = f"({step.graph_version[0]},{step.graph_version[1]})" if step.graph_version else "     "
            print(f"  {version} {step.action:<19} {step.outcome:<15} {step.delta or ''} {','.join(step.codes[:3])}")
        if report.blocked:
            print(f"  blocked (waiting for a dependency): {len(report.blocked)}")
        if args.review == "approve-all":
            print(f"  reviewers: {len(decided)} task(s) approved between cycles")
        print()

    # Records split by fetch time. Proposals approved between cycles are applied in the NEXT cycle, so
    # with reviewers a last cycle without new records applies what was approved after the final batch.
    stream.cycle_ids = [[r.record_id for r in cycle] for cycle in stream.cycles(args.cycles)]
    if args.review != "none":
        stream.cycle_ids.append([])

    aligned: dict[str, list] = {}  # record id -> Module 3 results (for the per-cycle summary)

    def live_aligner(extraction, record, kg):
        t = time.time()
        results = aligner(extraction, record, kg)
        aligned[record.record_id] = results
        print(f"  [Module 3] {record.record_id}: {len(results)} mention(s) aligned on KG r{kg.revision} "
              f"({time.time() - t:.0f}s)", flush=True)
        return results

    t0 = time.time()
    run = run_experiment(
        stream, kg_data, Variant.FULL, validation_config=validation,
        enrichment_config=load_policy_config(args.enrichment_policy),
        evolution_config=load_evolution_config(args.evolution_policy),
        review=approve_all if args.review == "approve-all" else None, reviewer_id="demo_reviewer",
        mesh=mesh, aligner=live_aligner, on_cycle=show,
    )
    print(f"cycles done in {time.time() - t0:.0f}s")
    runner, metrics, graph = run.runner, run.metrics, run.runner.graph
    print("metrics:", json.dumps({k: v for k, v in metrics.items() if k != "cycles"}, ensure_ascii=False))
    if isinstance(client, ExchangeChatClient):
        print(f"alignment agent answers (file exchange): {len(client.answered())}/{args.max_requests or '-'}")
    if isinstance(client, CappedChatClient):
        print(f"alignment agent requests used: {client.used}/{args.max_requests} (ledger {client.path})")

    # ---- outputs
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    run_of = {e.document_version_id: e.extraction_run_id for e in stream.extractions}
    stream.alignments = {}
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
    _write(out / "stream.json", stream_to_json(stream, note=(
        "Live run (scripts/run_live.py): real Module 1/2 records, alignments computed live by Module 3 on "
        f"{mesh.snapshot_id} with {alignment_config.policy_version}. Not expert-verified; no gold labels.")))
    _write(out / "kg_initial.json", kg_data)
    after = graph.to_fixture()
    _write(out / "kg_after.json", after)
    _write(out / "local_layer.json", {k: v for k, v in after.items() if k != "mesh_records"})
    _write(out / "alignments.json", rows)
    _write(out / "reports.json", [asdict(r) for r in runner.reports])
    _write(out / "metrics.json", metrics)
    _write(out / "relations.json", accepted_relations(graph.state, runner.upstream))
    print(f"\nmapping types: {dict(Counter(r['mapping_type'] for r in rows))}, "
          f"review: {sum(r['requires_review'] for r in rows)}/{len(rows)}")
    print(f"wrote {out}/ (stream.json, kg_after.json, local_layer.json, alignments.json, reports.json, metrics.json, "
          "relations.json)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
