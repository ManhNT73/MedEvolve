"""Coverage of a KG update following MINE (docs/coverage-evaluation.md, medevolve/evaluation/coverage.py).

Steps, each writing into --out:
  facts         The generator LLM writes 15 reference facts per document (MINE's prompt). facts.json;
                cache facts_cache.json; ledger llm_requests.json. --dry-run counts the requests.
  facts-export  facts_check/facts.csv for the optional manual check of the facts (MINE verified them by hand).
  facts-import  Reads the filled sheet: facts marked keep=0 leave every denominator (facts_check.json).
  retrieve      No model call. Projects G_0 and G_T (local layer + MeSH) to triples, embeds them (cached in
                --embed-dir) and writes each fact's context on both graphs: contexts.json.
  judge         Each judge scores every fact on G_0, then the facts it scored 0 there on G_T.
                judgments.json; cache judge_cache.json; same ledger. --dry-run counts the requests.
  human-export  human/pairs.csv: 60 random fact-KG pairs scored by every judge (MINE's judge validation).
  human-import  Reads the filled sheet as rater `human`.
  score         report.json and report.md.

  S1=out/vietmedkg_1plus9_20261129/doc1_v2/stream.json S2=out/vietmedkg_1plus9_20261129/docs2_10/stream.json
  O=out/coverage/all10
  .venv/Scripts/python scripts/evaluate_coverage.py facts --stream $S1 $S2 --out $O --dry-run
  .venv/Scripts/python scripts/evaluate_coverage.py facts --stream $S1 $S2 --out $O --max-requests N
  .venv/Scripts/python scripts/evaluate_coverage.py retrieve --stream $S1 $S2 --out $O \
      --g0-layer out/vietmedkg_1plus9_20261129/all10/local_layer_initial.json \
      --gt-layer out/vietmedkg_1plus9_20261129/all10/local_layer.json \
      --mesh-desc data/mesh/desc2026.xml --mesh-supp data/mesh/supp2026.xml
  .venv/Scripts/python scripts/evaluate_coverage.py judge --stream $S1 $S2 --out $O --dry-run
  .venv/Scripts/python scripts/evaluate_coverage.py judge --stream $S1 $S2 --out $O --max-requests N [--judges bio] [--workers 4]
  .venv/Scripts/python scripts/evaluate_coverage.py score --stream $S1 $S2 --out $O

Exit codes: 0 = done, 2 = stopped (request cap reached, or the provider refused: auth, billing, quota).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from evaluate_triples import load_dotenv  # noqa: E402

from medevolve.evaluation.coverage import (  # noqa: E402
    scr_names,
    GRAPHS,
    HUMAN,
    CoverageEvalConfig,
    EmbeddingStore,
    FactGenerator,
    FactItem,
    GraphIndex,
    MineJudge,
    SentenceTransformerEmbedder,
    export_fact_sheet,
    export_human_sheet,
    fact_batches,
    facts_for_gt,
    import_fact_sheet,
    import_human_sheet,
    load_config,
    load_facts,
    load_judgements,
    local_layer_triples,
    merge_judgements,
    mesh_triples,
    mine1_context,
    module2_triples,
    referenced_mesh_ids,
    render_markdown,
    run_parallel,
    sample_pairs,
    save_json,
    save_judgements,
    score_report,
)
from medevolve.evaluation.triple_quality import FatalJudgeError, text_client_for  # noqa: E402
from medevolve.llm import CappedChatClient, FileResponseCache  # noqa: E402
from medevolve.orchestration.stream import load_stream  # noqa: E402

DEFAULT_CONFIG = ROOT / "configs" / "coverage_eval.yaml"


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


def _check_version(path: Path, config: CoverageEvalConfig) -> None:
    if path.exists():
        found = json.loads(path.read_text(encoding="utf-8")).get("eval_version")
        if found != config.eval_version:
            raise SystemExit(f"{path} was written with eval_version {found!r}, config has {config.eval_version!r}: "
                             "use a new --out directory")


def _reject_logger(out: Path):
    lock = threading.Lock()

    def log(entry) -> None:  # malformed answers are not cached: keep them for diagnosis
        with lock, (out / "rejects.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return log


def _client(endpoint, args, needed: bool):
    if not needed:
        return None  # everything cached: no key needed
    return CappedChatClient(text_client_for(endpoint), max_requests=args.max_requests,
                            ledger_path=args.out / "llm_requests.json")


def _facts(args, config) -> tuple[list[FactItem], set[str]]:
    facts, data = load_facts(args.out / "facts.json")
    if not facts:
        raise SystemExit(f"no facts in {args.out / 'facts.json'}: run the facts step first")
    if data.get("eval_version") != config.eval_version:
        raise SystemExit(f"{args.out / 'facts.json'} has eval_version {data.get('eval_version')!r}")
    excluded: set[str] = set()
    check = args.out / "facts_check.json"
    if check.exists():
        excluded = {fid for fid, keep in json.loads(check.read_text(encoding="utf-8"))["keep"].items() if not keep}
    return facts, excluded


# --------------------------------------------------------------------------- steps


def cmd_facts(args, config: CoverageEvalConfig) -> int:
    texts = documents(args.stream, config)
    docs = list(texts)[: args.limit_documents] if args.limit_documents else list(texts)
    _check_version(args.out / "facts.json", config)
    old, data = load_facts(args.out / "facts.json")
    have = {f.document_version_id for f in old}
    cache = FileResponseCache(args.out / "facts_cache.json")
    probe = FactGenerator(config.generator, None, cache, prompt_version=config.facts_prompt_version,
                          n=config.facts_per_document, min_n=config.facts_min_per_document)
    todo = [d for d in docs if d not in have]
    requests = sum(not probe.is_cached(texts[d]) for d in todo)
    print(f"{len(docs)} documents, {len(have & set(docs))} with facts, generator {config.generator.model}: "
          f"{requests} requests to send")
    if args.dry_run or not todo:
        return 0
    if args.max_requests is None:
        raise SystemExit("--max-requests is required (or use --dry-run)")
    load_dotenv(ROOT / ".env")
    gen = FactGenerator(config.generator, _client(config.generator, args, requests > 0), cache,
                        prompt_version=config.facts_prompt_version, n=config.facts_per_document,
                        min_n=config.facts_min_per_document, on_reject=_reject_logger(args.out))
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
        save_json(args.out / "facts.json", {
            "eval_version": config.eval_version, "generator": config.generator.identity(),
            "prompt_version": config.facts_prompt_version, "facts_per_document": config.facts_per_document,
            "documents": sorted({f.document_version_id for f in facts}), "errors": errors, "model_versions": versions,
            "facts": [f.model_dump() for f in sorted(facts, key=lambda f: (f.document_version_id, f.no))]})

    try:
        run_parallel(lambda d: gen.generate(d, texts[d]), todo, workers=args.workers, on_result=save)
    except FatalJudgeError as exc:
        print(f"STOPPED: {exc}")
        return 2
    print(f"facts: {len(facts)} for {len({f.document_version_id for f in facts})} documents; errors: {errors or 'none'}")
    return 0


def cmd_facts_export(args, config) -> int:
    facts, _ = _facts(args, config)
    target = args.out / "facts_check"
    if (target / "facts.csv").exists() and not args.force:
        raise SystemExit(f"{target / 'facts.csv'} exists (may hold checks); pass --force to overwrite")
    manifest = export_fact_sheet(target, facts, documents(args.stream, config))
    print(f"{manifest['facts']} facts -> {target / 'facts.csv'}")
    return 0


def cmd_facts_import(args, config) -> int:
    facts, _ = _facts(args, config)
    keep = import_fact_sheet(args.sheet or args.out / "facts_check" / "facts.csv", [f.fact_id for f in facts])
    save_json(args.out / "facts_check.json", {"eval_version": config.eval_version, "keep": keep})
    print(f"checked {len(keep)} of {len(facts)} facts; removed {sum(not v for v in keep.values())}")
    return 0


def cmd_retrieve(args, config: CoverageEvalConfig) -> int:
    from medevolve.mesh import load_nlm_xml

    facts, _ = _facts(args, config)
    rc = config.retrieval
    t0 = time.time()
    print("loading MeSH ...", flush=True)
    snapshot = load_nlm_xml(args.mesh_desc, args.mesh_supp if rc.mesh_scr else None,
                            mesh_snapshot_id=args.mesh_snapshot_id)
    raw_layers = {g: json.loads(Path(p).read_text(encoding="utf-8")) for g, p in (("G0", args.g0_layer),
                                                                                   ("GT", args.gt_layer))}
    for graph, layer in raw_layers.items():
        if layer.get("mesh_snapshot_id") not in (None, args.mesh_snapshot_id):
            raise SystemExit(f"{graph} layer: mesh_snapshot_id {layer.get('mesh_snapshot_id')!r} != {args.mesh_snapshot_id!r}")
    extra_names: dict[str, str] = {}
    if not rc.mesh_scr and args.mesh_supp:  # SCRs are not triples, but name the few the local layer points to
        wanted = {r for layer in raw_layers.values() for r in referenced_mesh_ids(layer) if snapshot.get(r) is None}
        extra_names = scr_names(args.mesh_supp, wanted)
        print(f"SCR names: {len(extra_names)} of {len(wanted)} referenced records outside the descriptor set", flush=True)

    def mesh_label(node_id: str):
        rec = snapshot.get(node_id)
        return extra_names.get(node_id) if rec is None else rec.preferred_label

    g_mesh, mesh_counts = mesh_triples(snapshot, entry_terms=rc.mesh_entry_terms, scr=rc.mesh_scr)
    layers = {g: local_layer_triples(layer, mesh_label) for g, layer in raw_layers.items()}
    del raw_layers, snapshot
    print(f"triples: MeSH {len(g_mesh)}, local G0 {len(layers['G0'][0])}, local GT {len(layers['GT'][0])}; "
          f"unnamed nodes: {sorted(k for g in layers.values() for k in g[1] if k.startswith('unknown_node'))} "
          f"({time.time() - t0:.0f} s)", flush=True)

    store = EmbeddingStore(args.embed_dir, SentenceTransformerEmbedder(rc.embedding_model, rc.embed_batch_size))
    g0 = g_mesh + layers["G0"][0]
    gt = g_mesh + layers["GT"][0]
    print("building index ...", flush=True)
    index = GraphIndex(g0, gt, None, k1=rc.bm25_k1, b=rc.bm25_b)
    texts = [t.text for t in index.triples]
    t1 = time.time()
    store.ensure(texts + [f.text for f in facts],
                 on_progress=lambda done, total: print(f"  embedded {done}/{total} new texts ({time.time() - t1:.0f} s)",
                                                       flush=True))
    index.embeddings = store.rows(texts)
    del texts
    print(f"index: {len(index.triples)} triples, {int(index.added.sum())} added by the update "
          f"({time.time() - t0:.0f} s)", flush=True)

    fact_vectors = store.rows([f.text for f in facts])
    contexts: dict[str, dict] = {g: {} for g in GRAPHS}
    for i, f in enumerate(facts):
        for graph in GRAPHS:
            picked = index.retrieve(f.text, fact_vectors[i], graph, top_k=rc.top_k, hop_k=rc.hop_k, hops=rc.hops,
                                    bm25_weight=rc.bm25_weight)
            contexts[graph][f.fact_id] = index.context(picked)
    with_added = sum(any(c["added"]) for c in contexts["GT"].values())
    stats = {"mesh": dict(mesh_counts), "local_G0": dict(layers["G0"][1]), "local_GT": dict(layers["GT"][1]),
             "triples": len(index.triples), "G0": int(index.masks["G0"].sum()), "GT": int(index.masks["GT"].sum()),
             "added": int(index.added.sum()), "removed": int((index.masks["G0"] & ~index.masks["GT"]).sum()),
             "facts": len(facts), "gt_contexts_with_added_triple": with_added}
    save_json(args.out / "contexts.json", {
        "eval_version": config.eval_version, "retrieval": rc.model_dump(), "mesh_snapshot_id": args.mesh_snapshot_id,
        "g0_layer": str(args.g0_layer), "gt_layer": str(args.gt_layer), "stats": stats, "contexts": contexts})
    print(json.dumps(stats, indent=1))
    print(f"contexts: {args.out / 'contexts.json'} ({time.time() - t0:.0f} s)")
    return 0


def cmd_retrieve_m2(args, config: CoverageEvalConfig) -> int:
    """MINE-1 contexts on each document's own Module 2 triples (no model call)."""
    facts, _ = _facts(args, config)
    extractions = [e for p in args.stream for e in load_stream(p).extractions]
    graphs = module2_triples(extractions, config.languages, descriptions=config.mine1.include_descriptions)
    labels = {t.subject_id: t.subject for ts in graphs.values() for t in ts} | \
             {t.object_id: t.object for ts in graphs.values() for t in ts}
    rc = config.retrieval
    store = EmbeddingStore(args.embed_dir, SentenceTransformerEmbedder(rc.embedding_model, rc.embed_batch_size))
    store.ensure(list(labels.values()) + [f.text for f in facts])
    node_vectors = {n: store.rows([label])[0] for n, label in labels.items()}
    contexts = {}
    for f in facts:
        triples = graphs.get(f.document_version_id, [])
        contexts[f.fact_id] = mine1_context(triples, store.rows([f.text])[0], node_vectors,
                                            top_k_nodes=config.mine1.top_k_nodes, depth=config.mine1.depth)
    sizes = sorted(len(c["triples"]) for c in contexts.values())
    stats = {"documents": len(graphs), "triples": sum(len(v) for v in graphs.values()), "nodes": len(labels),
             "description_triples": sum(t.object_id.startswith("text:") for v in graphs.values() for t in v),
             "context_triples_median": sizes[len(sizes) // 2] if sizes else 0, "context_triples_max": sizes[-1] if sizes else 0,
             "facts_without_context": sum(1 for s in sizes if s == 0)}
    save_json(args.out / "contexts_m2.json", {"eval_version": config.eval_version, "mine1": config.mine1.identity(),
                                              "embedding_model": rc.embedding_model, "stats": stats, "contexts": contexts})
    print(json.dumps(stats, indent=1))
    return 0


def _contexts_m2(args, config) -> dict:
    path = args.out / "contexts_m2.json"
    if not path.exists():
        raise SystemExit(f"no {path}: run the retrieve-m2 step first")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("eval_version") != config.eval_version or data.get("mine1") != config.mine1.identity():
        raise SystemExit(f"{path} was built with another eval_version or mine1 config: rerun retrieve-m2")
    return data["contexts"]


def _contexts(args, config) -> dict:
    path = args.out / "contexts.json"
    if not path.exists():
        raise SystemExit(f"no {path}: run the retrieve step first")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("eval_version") != config.eval_version or data.get("retrieval") != config.retrieval.model_dump():
        raise SystemExit(f"{path} was built with another eval_version or retrieval config: rerun retrieve")
    return data["contexts"]


def cmd_judge(args, config: CoverageEvalConfig) -> int:
    if args.graph == "M2":
        return cmd_judge_m2(args, config)
    facts, excluded = _facts(args, config)
    facts = [f for f in facts if f.fact_id not in excluded]
    contexts = _contexts(args, config)
    missing = [f.fact_id for f in facts if any(f.fact_id not in contexts[g] for g in GRAPHS)]
    if missing:
        raise SystemExit(f"{len(missing)} facts have no context: rerun retrieve")
    if args.limit_documents:
        keep_docs = sorted({f.document_version_id for f in facts})[: args.limit_documents]
        facts = [f for f in facts if f.document_version_id in keep_docs]
    _check_version(args.out / "judgments.json", config)
    judges = [j for j in config.judges if not args.judges or j.name in args.judges]
    if args.judges and len(judges) != len(set(args.judges)):
        raise SystemExit(f"unknown judge in {args.judges}; configured: {[j.name for j in config.judges]}")
    store = load_judgements(args.out / "judgments.json")
    cache = FileResponseCache(args.out / "judge_cache.json")
    k = config.facts_per_call

    def items(graph, batch):
        return [(f, contexts[graph][f.fact_id]["triples"]) for f in batch]

    plans = {}
    for endpoint in judges:
        probe = MineJudge(endpoint, None, cache, prompt_version=config.judge_prompt_version)
        rows = store.get(endpoint.name, {})
        g0_batches = fact_batches(facts, k)
        g0_req = sum(not probe.is_cached(items("G0", b)) for b in g0_batches)
        known = [f for f in facts if f"G0:{f.fact_id}" in rows and rows[f"G0:{f.fact_id}"].status == "OK"]
        if len(known) == len(facts):
            gt_batches = fact_batches(facts_for_gt(facts, rows), k)
            gt_req, gt_note = sum(not probe.is_cached(items("GT", b)) for b in gt_batches), ""
        else:  # upper bound: every fact scored 0 on G_0
            gt_req, gt_note = len(fact_batches(facts, k)), " (upper bound: G_0 not finished)"
        plans[endpoint.name] = g0_req + gt_req
        print(f"  {endpoint.name}: G_0 {len(g0_batches)} calls, {g0_req} to send; G_T {gt_req} to send{gt_note}")
    print(f"{len(facts)} facts; requests to send: at most {sum(plans.values())}")
    if args.dry_run:
        return 0
    if args.max_requests is None:
        raise SystemExit("--max-requests is required (or use --dry-run)")
    load_dotenv(ROOT / ".env")

    def save(results) -> None:
        merge_judgements(store, results)
        save_judgements(args.out / "judgments.json", store, eval_version=config.eval_version)

    for endpoint in judges:
        judge = MineJudge(endpoint, _client(endpoint, args, plans[endpoint.name] > 0), cache,
                          prompt_version=config.judge_prompt_version, on_reject=_reject_logger(args.out))
        try:
            for graph in GRAPHS:
                todo = facts if graph == "G0" else facts_for_gt(facts, store.get(endpoint.name, {}))
                results = run_parallel(lambda b, g=graph: judge.judge(g, items(g, b)), fact_batches(todo, k),
                                       workers=args.workers, on_result=save)
                flat = [r for batch in results for r in batch]
                errors = sum(r.status == "ERROR" for r in flat)
                print(f"  {endpoint.name} {graph}: {len(flat) - errors} scored, {errors} errors")
        except FatalJudgeError as exc:
            print(f"STOPPED at judge {endpoint.name}: {exc}")
            return 2
    print(f"judgments: {args.out / 'judgments.json'}")
    return 0


def cmd_judge_m2(args, config: CoverageEvalConfig) -> int:
    """Every fact against its document's Module 2 triples (MINE-1 as published: all 15 facts)."""
    facts, excluded = _facts(args, config)
    facts = [f for f in facts if f.fact_id not in excluded]
    contexts = _contexts_m2(args, config)
    if args.limit_documents:
        keep_docs = sorted({f.document_version_id for f in facts})[: args.limit_documents]
        facts = [f for f in facts if f.document_version_id in keep_docs]
    _check_version(args.out / "judgments.json", config)
    judges = [j for j in config.judges if not args.judges or j.name in args.judges]
    store = load_judgements(args.out / "judgments.json")
    cache = FileResponseCache(args.out / "judge_cache.json")
    batches = fact_batches(facts, config.facts_per_call)

    def items(batch):
        return [(f, contexts[f.fact_id]["triples"]) for f in batch]

    plans = {j.name: sum(not MineJudge(j, None, cache, prompt_version=config.judge_prompt_version).is_cached(items(b))
                         for b in batches) for j in judges}
    for name, n in plans.items():
        print(f"  {name}: M2 {len(batches)} calls, {n} to send")
    print(f"{len(facts)} facts; requests to send: {sum(plans.values())}")
    if args.dry_run:
        return 0
    if args.max_requests is None:
        raise SystemExit("--max-requests is required (or use --dry-run)")
    load_dotenv(ROOT / ".env")

    def save(results) -> None:
        merge_judgements(store, results)
        save_judgements(args.out / "judgments.json", store, eval_version=config.eval_version)

    for endpoint in judges:
        judge = MineJudge(endpoint, _client(endpoint, args, plans[endpoint.name] > 0), cache,
                          prompt_version=config.judge_prompt_version, on_reject=_reject_logger(args.out))
        try:
            results = run_parallel(lambda b: judge.judge("M2", items(b)), batches, workers=args.workers, on_result=save)
        except FatalJudgeError as exc:
            print(f"STOPPED at judge {endpoint.name}: {exc}")
            return 2
        flat = [r for batch in results for r in batch]
        errors = sum(r.status == "ERROR" for r in flat)
        print(f"  {endpoint.name} M2: {len(flat) - errors} scored, {errors} errors")
    return 0


def cmd_human_export(args, config) -> int:
    facts, _ = _facts(args, config)
    target = args.out / "human" / "pairs.csv"
    if target.exists() and not args.force:
        raise SystemExit(f"{target} exists (may hold scores); pass --force to overwrite")
    store = load_judgements(args.out / "judgments.json")
    pairs = sample_pairs(store, args.pairs, config.seed)
    export_human_sheet(target, pairs, {f.fact_id: f for f in facts}, _contexts(args, config), seed=config.seed)
    save_json(args.out / "human" / "pairs.json", {"eval_version": config.eval_version, "pairs": pairs})
    print(f"{len(pairs)} pairs -> {target}")
    return 0


def cmd_human_import(args, config) -> int:
    pairs = json.loads((args.out / "human" / "pairs.json").read_text(encoding="utf-8"))["pairs"]
    rows, blank = import_human_sheet(args.sheet or args.out / "human" / "pairs.csv", pairs)
    store = load_judgements(args.out / "judgments.json")
    store[HUMAN] = {}
    merge_judgements(store, rows)
    save_judgements(args.out / "judgments.json", store, eval_version=config.eval_version)
    print(f"human: {len(rows)} scored, {blank} blank (of {len(pairs)})")
    return 0


def cmd_score(args, config) -> int:
    facts, excluded = _facts(args, config)
    _check_version(args.out / "judgments.json", config)
    store = load_judgements(args.out / "judgments.json")
    if not store:
        raise SystemExit(f"no judgements in {args.out / 'judgments.json'}")
    report = score_report(facts, store, _contexts(args, config), excluded=excluded)
    report["eval_version"] = config.eval_version
    report["generator"] = config.generator.model
    _write = args.out / "report.json"
    save_json(_write, report)
    (args.out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"report: {args.out / 'report.md'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("facts", "facts-export", "facts-import", "retrieve", "retrieve-m2", "judge", "human-export",
                 "human-import", "score"):
        p = sub.add_parser(name)
        p.add_argument("--stream", type=Path, nargs="+", required=True, help="stream.json files of the run")
        p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        p.add_argument("--out", type=Path, required=True)
        if name in ("facts", "judge"):
            p.add_argument("--max-requests", type=int, help="cap on model requests (ledger <out>/llm_requests.json)")
            p.add_argument("--dry-run", action="store_true", help="count the requests, send nothing")
            p.add_argument("--limit-documents", type=int, help="only the first N documents (trial)")
            p.add_argument("--workers", type=int, default=1, help="parallel calls (same results, faster)")
        if name == "judge":
            p.add_argument("--judges", nargs="+", help="only these judge names")
            p.add_argument("--graph", choices=["G0+GT", "M2"], default="G0+GT",
                           help="G0+GT = coverage of the update; M2 = MINE-1 on each document's Module 2 triples")
        if name == "retrieve-m2":
            p.add_argument("--embed-dir", type=Path, default=ROOT / "out" / "coverage" / "embeddings")
        if name == "retrieve":
            p.add_argument("--g0-layer", type=Path, required=True, help="local layer before the update")
            p.add_argument("--gt-layer", type=Path, required=True, help="local layer after the update")
            p.add_argument("--mesh-desc", type=Path, required=True)
            p.add_argument("--mesh-supp", type=Path)
            p.add_argument("--mesh-snapshot-id", default="mesh-desc2026-supp2026")
            p.add_argument("--embed-dir", type=Path, default=ROOT / "out" / "coverage" / "embeddings")
        if name in ("facts-export", "human-export"):
            p.add_argument("--force", action="store_true")
        if name == "human-export":
            p.add_argument("--pairs", type=int, default=60, help="MINE: 60 fact-KG pairs")
        if name in ("facts-import", "human-import"):
            p.add_argument("--sheet", type=Path)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    handler = {"facts": cmd_facts, "facts-export": cmd_facts_export, "facts-import": cmd_facts_import,
               "retrieve": cmd_retrieve, "retrieve-m2": cmd_retrieve_m2, "judge": cmd_judge, "human-export": cmd_human_export,
               "human-import": cmd_human_import, "score": cmd_score}[args.command]
    return handler(args, config)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
