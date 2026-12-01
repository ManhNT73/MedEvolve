"""Claim precision steps. Each reads the Module 2 triples of a stream (`stream.json` of run_live.py):

  judge         LLM judges score every triple of the selected documents -> selection.json, judgments.json,
                judge_cache.json.
  human-export  human/sheet.csv + human/documents/*.txt for the human rater (no LLM score shown).
  human-import  The filled sheet -> judgments.json as rater `human`.
  score         report.json + report.md.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from kg_eval.claims.human import export_human_sheet, import_human_sheet
from kg_eval.claims.judge import ClaimJudge, judge_triples, plan_requests
from kg_eval.claims.report import render_markdown, score_report
from kg_eval.claims.triples import (
    ClaimEvalConfig,
    extract_triples,
    extractor_models,
    sample_documents,
    triples_of,
)
from kg_eval.core.endpoints import HUMAN, check_judges_independent
from kg_eval.core.runner import Run, add_request_args, add_step, run_judges, select_judges
from kg_eval.core.scale import Judgement
from kg_eval.core.store import JudgementStore, write_json
from medevolve.llm import FileResponseCache
from medevolve.orchestration.stream import load_stream


class Selection:
    """The triples in scope and the documents chosen for the LLM judges and for the human rater."""

    def __init__(self, stream_path: Path, config: ClaimEvalConfig):
        stream = load_stream(stream_path)
        self.stream_path = stream_path
        self.texts = {r.record_id: r.text for r in stream.records}
        self.all_triples = extract_triples(stream.extractions, config.languages)
        self.extractor_models = sorted(extractor_models(stream.extractions, config.languages))
        documents = sorted({t.document_version_id for t in self.all_triples})
        self.llm_documents = sample_documents(documents, config.llm_documents, config.seed)
        self.human_documents = sample_documents(self.llm_documents, config.human_documents, config.seed + ":human")
        self.triples = triples_of(self.all_triples, self.llm_documents)

    def manifest(self, config: ClaimEvalConfig) -> dict:
        return {
            "eval_version": config.eval_version,
            "stream": str(self.stream_path),
            "languages": config.languages,
            "seed": config.seed,
            "extractor_models": self.extractor_models,
            "population_documents": len({t.document_version_id for t in self.all_triples}),
            "population_triples": len(self.all_triples),
            "llm_documents": self.llm_documents,
            "human_documents": self.human_documents,
            "triples": [t.model_dump() for t in self.triples],
        }


def _store(args, config: ClaimEvalConfig) -> JudgementStore:
    return JudgementStore(args.out / "judgments.json", Judgement, config.eval_version)


def cmd_judge(args, config: ClaimEvalConfig) -> int:
    sel = Selection(args.stream, config)
    check_judges_independent(config.judges, sel.extractor_models)
    store = _store(args, config)
    judges = select_judges(config.judges, args.judges)
    docs = sel.llm_documents[: args.limit_documents] if args.limit_documents else sel.llm_documents
    triples = triples_of(sel.triples, docs)
    if args.limit_triples:
        triples = triples[: args.limit_triples]  # trial only: use a separate --out (other batches, other cache keys)
    run = Run(args.out, args)
    cache = FileResponseCache(args.out / "judge_cache.json")
    k = config.max_triples_per_call

    plans = {j.name: plan_requests(ClaimJudge(j, None, cache, prompt_version=config.prompt_version), triples,
                                   sel.texts, k) for j in judges}
    print(f"{len(docs)} documents, {len(triples)} triples (extractor: {', '.join(sel.extractor_models)})")
    for name, p in plans.items():
        print(f"  {name}: {p['calls']} calls, {p['cached']} cached, {p['requests']} requests to send")
    print(f"requests to send: {sum(p['requests'] for p in plans.values())}")
    if not run.go_live():
        return 0
    write_json(args.out / "selection.json", sel.manifest(config))

    def work(endpoint) -> None:
        judge = ClaimJudge(endpoint, run.client(endpoint, plans[endpoint.name]["requests"] > 0), cache,
                           prompt_version=config.prompt_version, on_reject=run.log_reject)
        results = judge_triples(judge, triples, sel.texts, k, on_batch=store.merge, workers=run.workers)
        errors = sum(1 for r in results if r.status == "ERROR")
        print(f"  {endpoint.name}: {len(results) - errors} scored, {errors} errors")

    status = run_judges(judges, work)
    print(f"judgments: {store.path}")
    return status


def cmd_human_export(args, config: ClaimEvalConfig) -> int:
    sel = Selection(args.stream, config)
    target = args.out / "human"
    if (target / "sheet.csv").exists() and not args.force:
        raise SystemExit(f"{target / 'sheet.csv'} exists (may hold scores); pass --force to overwrite")
    manifest = export_human_sheet(target, sel.triples, sel.texts, sel.human_documents, seed=config.seed)
    print(f"{len(manifest['documents'])} documents, {manifest['triples']} triples -> {target / 'sheet.csv'}")
    return 0


def cmd_human_import(args, config: ClaimEvalConfig) -> int:
    sel = Selection(args.stream, config)
    store = _store(args, config)
    allowed = [t.triple_id for t in triples_of(sel.triples, sel.human_documents)]
    rows, blank = import_human_sheet(args.sheet or args.out / "human" / "sheet.csv", allowed)
    store.replace_rater(HUMAN, rows)
    print(f"human: {len(rows)} scored, {blank} blank (of {len(allowed)})")
    return 0


def cmd_score(args, config: ClaimEvalConfig) -> int:
    sel = Selection(args.stream, config)
    store = _store(args, config)
    if not store.raters:
        raise SystemExit(f"no judgements in {store.path}")
    report = score_report(sel.triples, store.raters, human_documents=sel.human_documents)
    report.update(eval_version=config.eval_version, extractor_models=sel.extractor_models, stream=str(args.stream))
    write_json(args.out / "report.json", report)
    (args.out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"report: {args.out / 'report.md'}")
    return 0


def register(experiments: argparse._SubParsersAction) -> None:
    parser = experiments.add_parser("claims", help="claim precision (MedKGent)", description=__doc__,
                                    formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = parser.add_subparsers(dest="step", required=True)
    for name, func, help in (
        ("judge", cmd_judge, "LLM judges score the triples of the selected documents"),
        ("human-export", cmd_human_export, "sheet for the human rater"),
        ("human-import", cmd_human_import, "read the filled human sheet"),
        ("score", cmd_score, "report.json and report.md"),
    ):
        p = add_step(steps, name, func, ClaimEvalConfig, "claims", help)
        p.add_argument("--stream", type=Path, required=True, help="stream.json with the Module 2 extractions")
        if name == "judge":
            add_request_args(p)
            p.add_argument("--limit-documents", type=int, help="only the first N selected documents (trial)")
            p.add_argument("--limit-triples", type=int, help="only the first N triples (trial; use its own --out)")
        if name == "human-export":
            p.add_argument("--force", action="store_true")
        if name == "human-import":
            p.add_argument("--sheet", type=Path)
