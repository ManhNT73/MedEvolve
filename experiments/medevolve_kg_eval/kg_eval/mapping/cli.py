"""Mapping precision steps:

  sample  Δ = G_T − G_0 → population of alignment links → stratified sample → selection.json (each item rendered
          with its excerpt and target concept; MeSH records read from the NLM XML).
  judge   Every judge scores the sample, in rounds: links left without a score are regrouped and asked again.
          Round 0 runs for every judge before any retry round, so a judge that fails a lot cannot use up the
          requests the others need for their first pass. -> judgments.json, judge_cache.json.
  score   report.json + report.md.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from kg_eval import REPO_ROOT
from kg_eval.core.endpoints import check_judges_independent
from kg_eval.core.runner import Run, add_request_args, add_step, guarded, select_judges
from kg_eval.core.scale import Judgement
from kg_eval.core.store import JudgementStore, check_eval_version, read_json, write_json
from kg_eval.mapping.judge import LinkJudge, link_batches, run_rounds
from kg_eval.mapping.population import MESH_PREFIX, MappingEvalConfig, population, stratified_sample
from kg_eval.mapping.render import LinkItem, first_anchor, load_mesh_info, render_items
from kg_eval.mapping.report import render_markdown, score_report
from medevolve.evaluation.kg_rule_metrics import EvidenceIndex, Layer
from medevolve.llm import FileResponseCache


def pipeline_models(alignment_records: list[Path], streams: list[dict]) -> list[str]:
    """Model ids of the pipeline: Module 2 (stream extractions), the Module 3 agent and its query translator
    (alignment records, JSONL). The judges must not be of their families."""
    models = {(e.get("model_metadata") or {}).get("model_id") for s in streams for e in s.get("extractions", [])}
    models.discard(None)
    for path in alignment_records:
        for line in path.read_text(encoding="utf-8").splitlines():
            ident = (json.loads(line).get("record") or {}).get("adjudicator_identity") or {}
            for m in (ident.get("model"), (ident.get("query_translation") or {}).get("model")):
                if m:
                    models.add(m)
    return sorted(models)


def _mesh_xml(args, mesh_snapshot_id: str | None) -> tuple[Path | None, Path | None]:
    """--mesh-desc-xml / --mesh-supp-xml, else data/mesh/<desc>.xml and <supp>.xml named by the snapshot id
    (mesh-desc2026-supp2026)."""
    m = re.fullmatch(r"mesh-(desc\d+)(?:-(supp\d+))?", mesh_snapshot_id or "")
    desc = args.mesh_desc_xml or (REPO_ROOT / "data/mesh" / f"{m.group(1)}.xml" if m else None)
    supp = args.mesh_supp_xml or (REPO_ROOT / "data/mesh" / f"{m.group(2)}.xml" if m and m.group(2) else None)
    return desc, supp


def cmd_sample(args, config: MappingEvalConfig) -> int:
    if (args.out / "selection.json").exists() and not args.force:
        raise SystemExit(f"{args.out / 'selection.json'} exists; pass --force to draw again")
    before, after = Layer.from_fixture(read_json(args.before)), Layer.from_fixture(read_json(args.after))
    merged: dict = {"records": [], "extractions": []}
    for p in args.stream:
        data = read_json(p)
        merged["records"] += data.get("records", [])
        merged["extractions"] += data.get("extractions", [])
    models = pipeline_models(args.alignments, [merged])
    evidence = EvidenceIndex.from_stream(merged)
    candidates, skipped = population(before, after)

    def usable(c) -> bool:
        return first_anchor(evidence, c.evidence_ids) is not None

    no_evidence = sum(1 for c in candidates if not usable(c))
    sample, sizes, alloc = stratified_sample(candidates, config.sample.size, config.sample.min_per_stratum,
                                             config.seed, usable=usable)
    wanted = {c.target_id for c in sample if c.target_id.startswith(MESH_PREFIX)}
    desc, supp = _mesh_xml(args, after.mesh_snapshot_id)
    if wanted and desc is None:
        raise SystemExit("no MeSH XML: pass --mesh-desc-xml")
    print(f"population {sizes} (left out: {skipped}, no anchored evidence: {no_evidence}); sample {alloc}")
    print(f"MeSH targets: {len(wanted)} from {desc}" + (f" + {supp}" if supp else ""))
    mesh = load_mesh_info(wanted, desc, supp) if wanted else {}
    items = render_items(sample, after=after, seed_ids=frozenset(before.concepts), evidence=evidence, mesh=mesh)
    write_json(args.out / "selection.json", {
        "eval_version": config.eval_version, "seed": config.seed, "before": str(args.before), "after": str(args.after),
        "streams": [str(p) for p in args.stream], "mesh_snapshot_id": after.mesh_snapshot_id,
        "pipeline_models": models, "population": sizes, "sample": alloc,
        "left_out": {**skipped, "no_anchored_evidence": no_evidence},
        "items": [it.model_dump() for it in items]})
    print(f"{len(items)} links -> {args.out / 'selection.json'}")
    return 0


def _selection(out: Path, config: MappingEvalConfig) -> tuple[dict, list[LinkItem]]:
    path = out / "selection.json"
    if not path.exists():
        raise SystemExit(f"no {path}: run the sample step first")
    check_eval_version(path, config.eval_version)
    sel = read_json(path)
    return sel, [LinkItem.model_validate(x) for x in sel["items"]]


def cmd_judge(args, config: MappingEvalConfig) -> int:
    sel, items = _selection(args.out, config)
    if not sel["pipeline_models"]:
        raise SystemExit("selection.json names no pipeline model: cannot check the judges' independence")
    check_judges_independent(config.judges, sel["pipeline_models"])
    judges = select_judges(config.judges, args.judges)
    k = config.max_links_per_call
    if args.limit_links:  # trial: the first calls of the full run (same batches, so their answers are reused)
        items = [it for b in link_batches(items, k) for it in b][: args.limit_links]
    run = Run(args.out, args)
    cache = FileResponseCache(args.out / "judge_cache.json")
    store = JudgementStore(args.out / "judgments.json", Judgement, config.eval_version)

    plan = {}
    for j in judges:
        probe = LinkJudge(j, None, cache, prompt_version=config.prompt_version)
        todo = [it for it in items if not store.scored(j.name, it.link_id)]
        plan[j.name] = sum(1 for b in link_batches(todo, k) if not probe.is_cached(b))
    print(f"{len(items)} links; round-0 requests: {plan} = {sum(plan.values())} "
          f"(+ up to {config.retry_rounds} retry rounds for links left without a score)")
    if not run.go_live():
        return 0

    # A judge the provider refused (auth, billing, quota) or that was unreachable gets no further request.
    dropped: dict[str, str] = {}
    stopped = False
    for phase in (range(0, 1), range(1, config.retry_rounds + 1)):
        for endpoint in judges:
            if endpoint.name in dropped:
                continue
            judge = LinkJudge(endpoint, run.client(endpoint), cache, prompt_version=config.prompt_version,
                              on_reject=run.log_reject)
            reached: list[bool] = []
            outcome = guarded(endpoint, lambda: reached.append(run_rounds(
                judge, items, k, phase, done=lambda link_id, n=endpoint.name: store.scored(n, link_id),
                on_batch=store.merge, workers=run.workers)))
            if outcome == "stopped":
                stopped = True
                break
            if outcome == "refused":
                dropped[endpoint.name] = "refused"
            elif reached == [False]:
                dropped[endpoint.name] = "unreachable"
        if stopped:
            break
    for endpoint in judges:
        ok = sum(1 for it in items if store.scored(endpoint.name, it.link_id))
        print(f"  {endpoint.name}: {ok}/{len(items)} scored")
    print(f"requests used: {run.requests_used()}/{run.max_requests}" + (f"; judges dropped: {dropped}" if dropped else ""))
    return 2 if stopped or "refused" in dropped.values() else 0


def cmd_score(args, config: MappingEvalConfig) -> int:
    sel, items = _selection(args.out, config)
    store = JudgementStore(args.out / "judgments.json", Judgement, config.eval_version)
    if not store.raters:
        raise SystemExit(f"no judgements in {store.path}")
    report = score_report(items, store.raters, sel["population"])
    report.update(eval_version=config.eval_version, pipeline_models=sel["pipeline_models"], left_out=sel["left_out"])
    write_json(args.out / "report.json", report)
    (args.out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"report: {args.out / 'report.md'}")
    return 0


def register(experiments: argparse._SubParsersAction) -> None:
    parser = experiments.add_parser("mapping", help="mapping precision (alignment links)", description=__doc__,
                                    formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = parser.add_subparsers(dest="step", required=True)
    p = add_step(steps, "sample", cmd_sample, MappingEvalConfig, "mapping", "draw the stratified sample of links")
    p.add_argument("--before", type=Path, required=True, help="G_0 local layer (KG fixture JSON)")
    p.add_argument("--after", type=Path, required=True, help="G_T local layer")
    p.add_argument("--stream", type=Path, nargs="+", required=True, help="stream.json of every run G_0 -> G_T")
    p.add_argument("--alignments", type=Path, nargs="+", required=True,
                   help="alignments.jsonl of the runs (pipeline model ids, for the judges' independence)")
    p.add_argument("--mesh-desc-xml", type=Path)
    p.add_argument("--mesh-supp-xml", type=Path)
    p.add_argument("--force", action="store_true")
    p = add_step(steps, "judge", cmd_judge, MappingEvalConfig, "mapping", "LLM judges score the sample")
    add_request_args(p)
    p.add_argument("--limit-links", type=int, help="trial: only the first N links (multiple of the batch size)")
    add_step(steps, "score", cmd_score, MappingEvalConfig, "mapping", "report.json and report.md")
