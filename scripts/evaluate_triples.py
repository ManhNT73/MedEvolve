"""Triple quality assessment following MedKGent (docs/triple-quality-evaluation.md).

Each step reads the Module 2 triples of a stream (`stream.json` written by run_live.py) and writes into --out:
  judge         LLM judges score every triple of the selected documents. Writes judgments.json, the cache
                judge_cache.json and the request ledger llm_requests.json. --dry-run only counts the
                requests: no key is needed and nothing is sent.
  human-export  Writes human/sheet.csv and human/documents/*.txt for the human rater. The sheet shows no
                LLM score.
  human-import  Reads the filled sheet into judgments.json as rater `human`.
  score         Writes report.json and report.md: validity per rater and per relation, each LLM against
                the human labels, and pairwise Cohen's kappa.

  .venv/Scripts/python scripts/evaluate_triples.py judge --stream S --out out/triple_quality/RUN --dry-run
  .venv/Scripts/python scripts/evaluate_triples.py judge --stream S --out out/triple_quality/RUN --max-requests N [--limit-documents 1] [--limit-triples 5] [--judges glm-5.3]
  .venv/Scripts/python scripts/evaluate_triples.py human-export --stream S --out out/triple_quality/RUN
  .venv/Scripts/python scripts/evaluate_triples.py human-import --stream S --out out/triple_quality/RUN [--sheet PATH]
  .venv/Scripts/python scripts/evaluate_triples.py score --stream S --out out/triple_quality/RUN

Exit codes: 0 = done, 2 = stopped (request cap reached, or the provider refused: auth, billing, quota).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.evaluation.triple_quality import (  # noqa: E402
    HUMAN,
    FatalJudgeError,
    TripleEvalConfig,
    TripleJudge,
    check_judges_independent,
    export_human_sheet,
    extract_triples,
    extractor_models,
    import_human_sheet,
    judge_triples,
    load_config,
    load_judgements,
    merge_judgements,
    plan_requests,
    render_markdown,
    sample_documents,
    save_judgements,
    score_report,
    text_client_for,
    triples_of,
)
from medevolve.llm import CappedChatClient, FileResponseCache  # noqa: E402
from medevolve.orchestration.stream import load_stream  # noqa: E402

DEFAULT_CONFIG = ROOT / "configs" / "triple_quality_eval.yaml"


def load_dotenv(path: Path) -> None:
    """Sets variables from .env that are not already set. Values are never printed."""
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


class Selection:
    """The triples in scope and the documents chosen for the LLM judges and for the human rater."""

    def __init__(self, stream_path: Path, config: TripleEvalConfig):
        stream = load_stream(stream_path)
        self.texts = {r.record_id: r.text for r in stream.records}
        self.all_triples = extract_triples(stream.extractions, config.languages)
        self.extractor_models = sorted(extractor_models(stream.extractions, config.languages))
        documents = sorted({t.document_version_id for t in self.all_triples})
        self.llm_documents = sample_documents(documents, config.llm_documents, config.seed)
        self.human_documents = sample_documents(self.llm_documents, config.human_documents, config.seed + ":human")
        self.triples = triples_of(self.all_triples, self.llm_documents)

    def manifest(self, stream_path: Path, config: TripleEvalConfig) -> dict:
        return {
            "eval_version": config.eval_version,
            "stream": str(stream_path),
            "languages": config.languages,
            "seed": config.seed,
            "extractor_models": self.extractor_models,
            "population_documents": len({t.document_version_id for t in self.all_triples}),
            "population_triples": len(self.all_triples),
            "llm_documents": self.llm_documents,
            "human_documents": self.human_documents,
            "triples": [t.model_dump() for t in self.triples],
        }


def _check_eval_version(out: Path, config: TripleEvalConfig) -> None:
    path = out / "judgments.json"
    if path.exists():
        found = json.loads(path.read_text(encoding="utf-8")).get("eval_version")
        if found != config.eval_version:
            raise SystemExit(f"{path} was written with eval_version {found!r}, config has {config.eval_version!r}: "
                             "use a new --out directory")


def cmd_judge(args, config: TripleEvalConfig, sel: Selection) -> int:
    check_judges_independent(config, sel.extractor_models)
    _check_eval_version(args.out, config)
    judges = [j for j in config.judges if not args.judges or j.name in args.judges]
    if args.judges and len(judges) != len(set(args.judges)):
        raise SystemExit(f"unknown judge in {args.judges}; configured: {[j.name for j in config.judges]}")
    docs = sel.llm_documents[: args.limit_documents] if args.limit_documents else sel.llm_documents
    triples = triples_of(sel.triples, docs)
    if args.limit_triples:
        triples = triples[: args.limit_triples]  # trial only: use a separate --out (other batches, other cache keys)
    cache = FileResponseCache(args.out / "judge_cache.json")

    plans = {j.name: plan_requests(TripleJudge(j, None, cache, config.prompt_version), triples, sel.texts,
                                   config.max_triples_per_call) for j in judges}
    total = sum(p["requests"] for p in plans.values())
    print(f"{len(docs)} documents, {len(triples)} triples (extractor: {', '.join(sel.extractor_models)})")
    for name, p in plans.items():
        print(f"  {name}: {p['calls']} calls, {p['cached']} cached, {p['requests']} requests to send")
    print(f"requests to send: {total}")
    if args.dry_run:
        return 0
    if args.max_requests is None:
        raise SystemExit("--max-requests is required (or use --dry-run)")

    load_dotenv(ROOT / ".env")
    _write_json(args.out / "selection.json", sel.manifest(args.stream, config))
    store = load_judgements(args.out / "judgments.json")
    ledger = args.out / "llm_requests.json"

    def save(results) -> None:
        merge_judgements(store, results)
        save_judgements(args.out / "judgments.json", store, eval_version=config.eval_version)

    reject_lock = threading.Lock()

    def log_reject(entry) -> None:  # malformed answers are not cached: keep them for diagnosis (any thread)
        with reject_lock, (args.out / "judge_rejects.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    for endpoint in judges:
        if plans[endpoint.name]["requests"]:
            client = CappedChatClient(text_client_for(endpoint), max_requests=args.max_requests, ledger_path=ledger)
        else:
            client = None  # everything cached: no key needed
        judge = TripleJudge(endpoint, client, cache, config.prompt_version, on_reject=log_reject)
        try:
            results = judge_triples(judge, triples, sel.texts, config.max_triples_per_call, on_batch=save,
                                    workers=args.workers)
        except FatalJudgeError as exc:
            print(f"STOPPED at judge {endpoint.name}: {exc}")
            return 2
        errors = sum(1 for r in results if r.status == "ERROR")
        print(f"  {endpoint.name}: {len(results) - errors} scored, {errors} errors")
    print(f"judgments: {args.out / 'judgments.json'}")
    return 0


def cmd_human_export(args, config: TripleEvalConfig, sel: Selection) -> int:
    target = args.out / "human"
    if (target / "sheet.csv").exists() and not args.force:
        raise SystemExit(f"{target / 'sheet.csv'} exists (may hold scores); pass --force to overwrite")
    manifest = export_human_sheet(target, sel.triples, sel.texts, sel.human_documents, seed=config.seed)
    print(f"{len(manifest['documents'])} documents, {manifest['triples']} triples -> {target / 'sheet.csv'}")
    return 0


def cmd_human_import(args, config: TripleEvalConfig, sel: Selection) -> int:
    _check_eval_version(args.out, config)
    sheet = args.sheet or args.out / "human" / "sheet.csv"
    allowed = [t.triple_id for t in triples_of(sel.triples, sel.human_documents)]
    rows, blank = import_human_sheet(sheet, allowed)
    store = load_judgements(args.out / "judgments.json")
    store[HUMAN] = {}  # the sheet is the whole human pass: re-importing replaces it
    merge_judgements(store, rows)
    save_judgements(args.out / "judgments.json", store, eval_version=config.eval_version)
    print(f"human: {len(rows)} scored, {blank} blank (of {len(allowed)})")
    return 0


def cmd_score(args, config: TripleEvalConfig, sel: Selection) -> int:
    _check_eval_version(args.out, config)
    store = load_judgements(args.out / "judgments.json")
    if not store:
        raise SystemExit(f"no judgements in {args.out / 'judgments.json'}")
    report = score_report(sel.triples, store, human_documents=sel.human_documents)
    report["eval_version"] = config.eval_version
    report["extractor_models"] = sel.extractor_models
    report["stream"] = str(args.stream)
    _write_json(args.out / "report.json", report)
    (args.out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"report: {args.out / 'report.md'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("judge", "human-export", "human-import", "score"):
        p = sub.add_parser(name)
        p.add_argument("--stream", type=Path, required=True, help="stream.json with the Module 2 extractions")
        p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        p.add_argument("--out", type=Path, required=True)
        if name == "judge":
            p.add_argument("--max-requests", type=int, help="cap on model requests (ledger <out>/llm_requests.json)")
            p.add_argument("--dry-run", action="store_true", help="count the requests, send nothing")
            p.add_argument("--limit-documents", type=int, help="only the first N selected documents (trial)")
            p.add_argument("--limit-triples", type=int, help="only the first N triples (trial; use its own --out)")
            p.add_argument("--judges", nargs="+", help="only these judge names")
            p.add_argument("--workers", type=int, default=1, help="parallel calls per judge (same results, faster)")
        if name == "human-export":
            p.add_argument("--force", action="store_true")
        if name == "human-import":
            p.add_argument("--sheet", type=Path)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    sel = Selection(args.stream, config)
    handler = {"judge": cmd_judge, "human-export": cmd_human_export, "human-import": cmd_human_import,
               "score": cmd_score}[args.command]
    return handler(args, config, sel)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
