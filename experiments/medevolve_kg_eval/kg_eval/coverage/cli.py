"""Coverage steps, each writing into --out:

  facts         The generator writes 15 reference facts per document (MINE's prompt) -> facts.json, facts_cache.json.
  facts-export  facts_check/facts.csv for the optional manual check of the facts (MINE checked them by hand).
  facts-import  The filled sheet: facts marked keep=0 leave every denominator -> facts_check.json.
  retrieve      No model call. G_0 and G_T (local layer + MeSH) as triples, embedded (cached in --embed-dir),
                and each fact's MINE-2 context on both graphs -> contexts.json.
  retrieve-m2   No model call. Each fact's MINE-1 context on its document's own Module 2 output -> contexts_m2.json.
  judge         Each judge scores every fact on G_0, then the facts it scored 0 there on G_T (--graph M2: every
                fact on its document's Module 2 output) -> judgments.json, judge_cache.json.
  human-export  human/pairs.csv: random fact-KG pairs every judge scored (MINE: 60), for the human check.
  human-import  The filled sheet as rater `human`.
  score         report.json + report.md.
"""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from pathlib import Path

from kg_eval import REPO_ROOT
from kg_eval.core.endpoints import HUMAN
from kg_eval.core.model import run_parallel
from kg_eval.core.runner import Run, add_request_args, add_step, run_judges, select_judges
from kg_eval.core.store import JudgementStore, check_eval_version, read_json, write_json
from kg_eval.coverage.config import CoverageEvalConfig
from kg_eval.coverage.facts import FactGenerator, FactItem, export_fact_sheet, import_fact_sheet, load_facts
from kg_eval.coverage.graph import local_layer_triples, mesh_triples, module2_triples, referenced_mesh_ids, scr_names
from kg_eval.coverage.judge import (
    GRAPHS,
    FactJudgement,
    MineJudge,
    export_human_sheet,
    fact_batches,
    facts_for_gt,
    import_human_sheet,
    sample_pairs,
)
from kg_eval.coverage.report import render_markdown, score_report
from kg_eval.coverage.retrieval import EmbeddingStore, GraphIndex, SentenceTransformerEmbedder, mine1_context
from medevolve.llm import FileResponseCache
from medevolve.orchestration.stream import load_stream

DEFAULT_EMBED_DIR = REPO_ROOT / "out" / "coverage" / "embeddings"


def documents(stream_paths: list[Path], config: CoverageEvalConfig) -> dict[str, str]:
    """{document_version_id: normalized text} of the in-scope documents that have an extraction."""
    texts: dict[str, str] = {}
    for path in stream_paths:
        stream = load_stream(path)
        extracted = {e.document_version_id for e in stream.extractions if e.language in config.languages}
        for r in stream.records:
            if r.record_id in extracted:
                if r.record_id in texts and texts[r.record_id] != r.text:
                    raise SystemExit(f"{r.record_id}: two different texts in the streams")
                texts[r.record_id] = r.text
    return dict(sorted(texts.items()))


def _facts(out: Path, config: CoverageEvalConfig) -> tuple[list[FactItem], set[str]]:
    """The facts and the ids the manual check removed."""
    facts, data = load_facts(out / "facts.json")
    if not facts:
        raise SystemExit(f"no facts in {out / 'facts.json'}: run the facts step first")
    check_eval_version(out / "facts.json", config.eval_version)
    excluded: set[str] = set()
    if (out / "facts_check.json").exists():
        excluded = {fid for fid, keep in read_json(out / "facts_check.json")["keep"].items() if not keep}
    return facts, excluded


def _contexts(out: Path, config: CoverageEvalConfig, graph: str) -> dict[str, dict]:
    """{graph: {fact_id: context}} for G_0 + G_T (contexts.json) or for M2 (contexts_m2.json); refused when built
    with another eval_version or retrieval config."""
    name, step = ("contexts_m2.json", "retrieve-m2") if graph == "M2" else ("contexts.json", "retrieve")
    path = out / name
    if not path.exists():
        raise SystemExit(f"no {path}: run the {step} step first")
    data = read_json(path)
    built_with = data.get("mine1") if graph == "M2" else data.get("retrieval")
    expected = config.mine1.identity() if graph == "M2" else config.retrieval.model_dump()
    if data.get("eval_version") != config.eval_version or built_with != expected:
        raise SystemExit(f"{path} was built with another eval_version or retrieval config: rerun {step}")
    return {"M2": data["contexts"]} if graph == "M2" else data["contexts"]


def _store(out: Path, config: CoverageEvalConfig) -> JudgementStore:
    return JudgementStore(out / "judgments.json", FactJudgement, config.eval_version)


def _limit(facts: list[FactItem], n: int | None) -> list[FactItem]:
    if not n:
        return facts
    keep = sorted({f.document_version_id for f in facts})[:n]
    return [f for f in facts if f.document_version_id in keep]


# --------------------------------------------------------------------------- steps


def cmd_facts(args, config: CoverageEvalConfig) -> int:
    texts = documents(args.stream, config)
    docs = list(texts)[: args.limit_documents] if args.limit_documents else list(texts)
    check_eval_version(args.out / "facts.json", config.eval_version)
    old, data = load_facts(args.out / "facts.json")
    have = {f.document_version_id for f in old}
    run = Run(args.out, args)
    cache = FileResponseCache(args.out / "facts_cache.json")
    gen = FactGenerator(config.generator, None, cache, prompt_version=config.facts_prompt_version,
                        n=config.facts_per_document, on_reject=run.log_reject)
    todo = [d for d in docs if d not in have]
    requests = sum(not gen.is_cached(texts[d]) for d in todo)
    print(f"{len(docs)} documents, {len(have & set(docs))} with facts, generator {config.generator.model}: "
          f"{requests} requests to send")
    if not todo or not run.go_live():
        return 0
    gen.client = run.client(config.generator, requests > 0)
    facts = list(old)
    errors = dict(data.get("errors", {}))
    versions = dict(data.get("model_versions", {}))

    def save(result) -> None:
        doc = result["document_version_id"]
        if result["status"] == "OK":
            facts.extend(result["facts"])
            errors.pop(doc, None)
            if result["model_version"]:
                versions[doc] = result["model_version"]
        else:
            errors[doc] = result["error"]
        write_json(args.out / "facts.json", {
            "eval_version": config.eval_version, "generator": config.generator.identity(),
            "prompt_version": config.facts_prompt_version, "facts_per_document": config.facts_per_document,
            "documents": sorted({f.document_version_id for f in facts}), "errors": errors, "model_versions": versions,
            "facts": [f.model_dump() for f in sorted(facts, key=lambda f: (f.document_version_id, f.no))]})

    status = run_judges([config.generator], lambda _: run_parallel(lambda d: gen.generate(d, texts[d]), todo,
                                                                   workers=run.workers, on_result=save))
    print(f"facts: {len(facts)} for {len({f.document_version_id for f in facts})} documents; errors: {errors or 'none'}")
    return status


def cmd_facts_export(args, config: CoverageEvalConfig) -> int:
    facts, _ = _facts(args.out, config)
    target = args.out / "facts_check"
    if (target / "facts.csv").exists() and not args.force:
        raise SystemExit(f"{target / 'facts.csv'} exists (may hold checks); pass --force to overwrite")
    manifest = export_fact_sheet(target, facts, documents(args.stream, config))
    print(f"{manifest['facts']} facts -> {target / 'facts.csv'}")
    return 0


def cmd_facts_import(args, config: CoverageEvalConfig) -> int:
    facts, _ = _facts(args.out, config)
    keep = import_fact_sheet(args.sheet or args.out / "facts_check" / "facts.csv", [f.fact_id for f in facts])
    write_json(args.out / "facts_check.json", {"eval_version": config.eval_version, "keep": keep})
    print(f"checked {len(keep)} of {len(facts)} facts; removed {sum(not v for v in keep.values())}")
    return 0


def _project_graphs(args, rc, log) -> tuple[list, Counter, dict[str, tuple[list, Counter]]]:
    """(MeSH triples, their counts, {G0/GT: (local layer triples, counts)}). The MeSH snapshot (~GBs at SCR scale)
    is freed when this returns."""
    from medevolve.mesh import load_nlm_xml

    log("loading MeSH")
    snapshot = load_nlm_xml(args.mesh_desc, args.mesh_supp if rc.mesh_scr else None,
                            mesh_snapshot_id=args.mesh_snapshot_id)
    raw_layers = {"G0": read_json(args.g0_layer), "GT": read_json(args.gt_layer)}
    for graph, layer in raw_layers.items():
        if layer.get("mesh_snapshot_id") not in (None, args.mesh_snapshot_id):
            raise SystemExit(f"{graph} layer: mesh_snapshot_id {layer.get('mesh_snapshot_id')!r} != {args.mesh_snapshot_id!r}")
    extra_names: dict[str, str] = {}
    if not rc.mesh_scr and args.mesh_supp:  # SCRs are not triples, but name the few the local layer points to
        wanted = {r for layer in raw_layers.values() for r in referenced_mesh_ids(layer) if snapshot.get(r) is None}
        extra_names = scr_names(args.mesh_supp, wanted)
        log(f"SCR names: {len(extra_names)} of {len(wanted)} referenced records outside the descriptor set")

    def mesh_label(node_id: str):
        rec = snapshot.get(node_id)
        return extra_names.get(node_id) if rec is None else rec.preferred_label

    g_mesh, mesh_counts = mesh_triples(snapshot, entry_terms=rc.mesh_entry_terms, scr=rc.mesh_scr)
    return g_mesh, mesh_counts, {g: local_layer_triples(layer, mesh_label) for g, layer in raw_layers.items()}


def cmd_retrieve(args, config: CoverageEvalConfig) -> int:
    facts, _ = _facts(args.out, config)
    rc = config.retrieval
    t0 = time.time()

    def log(message: str) -> None:
        print(f"{message} ({time.time() - t0:.0f} s)", flush=True)

    g_mesh, mesh_counts, layers = _project_graphs(args, rc, log)
    log(f"triples: MeSH {len(g_mesh)}, local G0 {len(layers['G0'][0])}, local GT {len(layers['GT'][0])}; unnamed nodes: "
        f"{sorted(k for g in layers.values() for k in g[1] if k.startswith('unknown_node'))}")

    store = EmbeddingStore(args.embed_dir, SentenceTransformerEmbedder(rc.embedding_model, rc.embed_batch_size))
    index = GraphIndex(g_mesh + layers["G0"][0], g_mesh + layers["GT"][0], None, k1=rc.bm25_k1, b=rc.bm25_b)
    texts = [t.text for t in index.triples]
    store.ensure(texts + [f.text for f in facts],
                 on_progress=lambda done, total: log(f"  embedded {done}/{total} new texts"))
    index.embeddings = store.rows(texts)
    del texts
    log(f"index: {len(index.triples)} triples, {int(index.added.sum())} added by the update")

    fact_vectors = store.rows([f.text for f in facts])
    contexts: dict[str, dict] = {g: {} for g in GRAPHS}
    for i, f in enumerate(facts):
        for graph in GRAPHS:
            picked = index.retrieve(f.text, fact_vectors[i], graph, top_k=rc.top_k, hop_k=rc.hop_k, hops=rc.hops,
                                    bm25_weight=rc.bm25_weight)
            contexts[graph][f.fact_id] = index.context(picked)
    stats = {"mesh": dict(mesh_counts), "local_G0": dict(layers["G0"][1]), "local_GT": dict(layers["GT"][1]),
             "triples": len(index.triples), "G0": int(index.masks["G0"].sum()), "GT": int(index.masks["GT"].sum()),
             "added": int(index.added.sum()), "removed": int((index.masks["G0"] & ~index.masks["GT"]).sum()),
             "facts": len(facts), "gt_contexts_with_added_triple": sum(any(c["added"]) for c in contexts["GT"].values())}
    write_json(args.out / "contexts.json", {
        "eval_version": config.eval_version, "retrieval": rc.model_dump(), "mesh_snapshot_id": args.mesh_snapshot_id,
        "g0_layer": str(args.g0_layer), "gt_layer": str(args.gt_layer), "stats": stats, "contexts": contexts})
    print(json.dumps(stats, indent=1))
    log(f"contexts: {args.out / 'contexts.json'}")
    return 0


def cmd_retrieve_m2(args, config: CoverageEvalConfig) -> int:
    facts, _ = _facts(args.out, config)
    extractions = [e for p in args.stream for e in load_stream(p).extractions]
    graphs = module2_triples(extractions, config.languages, descriptions=config.mine1.include_descriptions)
    labels = {t.subject_id: t.subject for ts in graphs.values() for t in ts} | \
             {t.object_id: t.object for ts in graphs.values() for t in ts}
    rc = config.retrieval
    store = EmbeddingStore(args.embed_dir, SentenceTransformerEmbedder(rc.embedding_model, rc.embed_batch_size))
    store.ensure(list(labels.values()) + [f.text for f in facts])
    node_vectors = {n: store.rows([label])[0] for n, label in labels.items()}
    contexts = {f.fact_id: mine1_context(graphs.get(f.document_version_id, []), store.rows([f.text])[0], node_vectors,
                                         top_k_nodes=config.mine1.top_k_nodes, depth=config.mine1.depth)
                for f in facts}
    sizes = sorted(len(c["triples"]) for c in contexts.values())
    stats = {"documents": len(graphs), "triples": sum(len(v) for v in graphs.values()), "nodes": len(labels),
             "description_triples": sum(t.object_id.startswith("text:") for v in graphs.values() for t in v),
             "context_triples_median": sizes[len(sizes) // 2] if sizes else 0,
             "context_triples_max": sizes[-1] if sizes else 0, "facts_without_context": sum(1 for s in sizes if s == 0)}
    write_json(args.out / "contexts_m2.json", {"eval_version": config.eval_version, "mine1": config.mine1.identity(),
                                               "embedding_model": rc.embedding_model, "stats": stats, "contexts": contexts})
    print(json.dumps(stats, indent=1))
    return 0


def cmd_judge(args, config: CoverageEvalConfig) -> int:
    """G0+GT: every fact on G_0, then on G_T the facts this judge scored 0 on G_0. M2: every fact on its document's
    Module 2 output (MINE-1 as published)."""
    facts, excluded = _facts(args.out, config)
    facts = _limit([f for f in facts if f.fact_id not in excluded], args.limit_documents)
    graphs = ("M2",) if args.graph == "M2" else GRAPHS
    contexts = _contexts(args.out, config, graphs[0])
    missing = [f.fact_id for f in facts if any(f.fact_id not in contexts[g] for g in graphs)]
    if missing:
        raise SystemExit(f"{len(missing)} facts have no context: rerun the retrieve step")
    store = _store(args.out, config)
    judges = select_judges(config.judges, args.judges)
    run = Run(args.out, args)
    cache = FileResponseCache(args.out / "judge_cache.json")
    k = config.facts_per_call

    def items(graph: str, batch: list[FactItem]):
        return [(f, contexts[graph][f.fact_id]["triples"]) for f in batch]

    def todo(graph: str, rater: str) -> list[FactItem]:
        return facts_for_gt(facts, store.rows(rater)) if graph == "GT" else facts

    plans = {}
    for endpoint in judges:
        probe = MineJudge(endpoint, None, cache, prompt_version=config.judge_prompt_version)
        first = fact_batches(facts, k)
        to_send = sum(not probe.is_cached(items(graphs[0], b)) for b in first)
        note = f"{graphs[0]} {len(first)} calls, {to_send} to send"
        if "GT" in graphs:
            if all(store.scored(endpoint.name, f"G0:{f.fact_id}") for f in facts):
                gt = sum(not probe.is_cached(items("GT", b)) for b in fact_batches(todo("GT", endpoint.name), k))
                note += f"; GT {gt} to send"
            else:  # upper bound: every fact scored 0 on G_0
                gt = len(first)
                note += f"; GT {gt} to send (upper bound: G_0 not finished)"
            to_send += gt
        plans[endpoint.name] = to_send
        print(f"  {endpoint.name}: {note}")
    print(f"{len(facts)} facts; requests to send: at most {sum(plans.values())}")
    if not run.go_live():
        return 0

    def work(endpoint) -> None:
        judge = MineJudge(endpoint, run.client(endpoint, plans[endpoint.name] > 0), cache,
                          prompt_version=config.judge_prompt_version, on_reject=run.log_reject)
        for graph in graphs:  # G_T after G_0: its facts depend on the G_0 scores
            results = run_parallel(lambda b, g=graph: judge.judge(g, items(g, b)), fact_batches(todo(graph, endpoint.name), k),
                                   workers=run.workers, on_result=store.merge)
            flat = [r for batch in results for r in batch]
            errors = sum(r.status == "ERROR" for r in flat)
            print(f"  {endpoint.name} {graph}: {len(flat) - errors} scored, {errors} errors")

    status = run_judges(judges, work)
    print(f"judgments: {store.path}")
    return status


def cmd_human_export(args, config: CoverageEvalConfig) -> int:
    facts, _ = _facts(args.out, config)
    target = args.out / "human" / "pairs.csv"
    if target.exists() and not args.force:
        raise SystemExit(f"{target} exists (may hold scores); pass --force to overwrite")
    pairs = sample_pairs(_store(args.out, config).raters, args.pairs, config.seed)
    export_human_sheet(target, pairs, {f.fact_id: f for f in facts}, _contexts(args.out, config, "G0"), seed=config.seed)
    write_json(args.out / "human" / "pairs.json", {"eval_version": config.eval_version, "pairs": pairs})
    print(f"{len(pairs)} pairs -> {target}")
    return 0


def cmd_human_import(args, config: CoverageEvalConfig) -> int:
    pairs = read_json(args.out / "human" / "pairs.json")["pairs"]
    rows, blank = import_human_sheet(args.sheet or args.out / "human" / "pairs.csv", pairs)
    _store(args.out, config).replace_rater(HUMAN, rows)
    print(f"human: {len(rows)} scored, {blank} blank (of {len(pairs)})")
    return 0


def cmd_score(args, config: CoverageEvalConfig) -> int:
    facts, excluded = _facts(args.out, config)
    store = _store(args.out, config)
    if not store.raters:
        raise SystemExit(f"no judgements in {store.path}")
    report = score_report(facts, store.raters, _contexts(args.out, config, "G0"), excluded=excluded)
    report.update(eval_version=config.eval_version, generator=config.generator.model)
    write_json(args.out / "report.json", report)
    (args.out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"report: {args.out / 'report.md'}")
    return 0


def register(experiments: argparse._SubParsersAction) -> None:
    parser = experiments.add_parser("coverage", help="coverage of the KG update (MINE)", description=__doc__,
                                    formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = parser.add_subparsers(dest="step", required=True)

    def step(name, func, help, *, stream: bool = False):
        p = add_step(steps, name, func, CoverageEvalConfig, "coverage", help)
        if stream:
            p.add_argument("--stream", type=Path, nargs="+", required=True, help="stream.json files of the run")
        return p

    p = step("facts", cmd_facts, "reference facts per document", stream=True)
    add_request_args(p, judges=False)
    p.add_argument("--limit-documents", type=int, help="only the first N documents (trial)")
    p = step("facts-export", cmd_facts_export, "sheet for the manual check of the facts", stream=True)
    p.add_argument("--force", action="store_true")
    p = step("facts-import", cmd_facts_import, "read the filled fact sheet")
    p.add_argument("--sheet", type=Path)
    p = step("retrieve", cmd_retrieve, "MINE-2 contexts on G_0 and G_T (no model call)")
    p.add_argument("--g0-layer", type=Path, required=True, help="local layer before the update")
    p.add_argument("--gt-layer", type=Path, required=True, help="local layer after the update")
    p.add_argument("--mesh-desc", type=Path, required=True)
    p.add_argument("--mesh-supp", type=Path)
    p.add_argument("--mesh-snapshot-id", default="mesh-desc2026-supp2026")
    p.add_argument("--embed-dir", type=Path, default=DEFAULT_EMBED_DIR)
    p = step("retrieve-m2", cmd_retrieve_m2, "MINE-1 contexts on each document's Module 2 output (no model call)",
             stream=True)
    p.add_argument("--embed-dir", type=Path, default=DEFAULT_EMBED_DIR)
    p = step("judge", cmd_judge, "judges score the facts against their contexts")
    add_request_args(p)
    p.add_argument("--graph", choices=["G0+GT", "M2"], default="G0+GT",
                   help="G0+GT = coverage of the update; M2 = MINE-1 on each document's Module 2 output")
    p.add_argument("--limit-documents", type=int, help="only the first N documents (trial)")
    p = step("human-export", cmd_human_export, "random fact-KG pairs for the human check")
    p.add_argument("--pairs", type=int, default=60, help="MINE: 60 fact-KG pairs")
    p.add_argument("--force", action="store_true")
    p = step("human-import", cmd_human_import, "read the filled human sheet")
    p.add_argument("--sheet", type=Path)
    step("score", cmd_score, "report.json and report.md")
