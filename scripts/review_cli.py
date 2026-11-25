"""Interactive terminal review for the two human gates of the pipeline.

  python scripts/review_cli.py proposals review/full.json [--reviewer ID]
      Module 5 proposal review between cycles (the JSON decision file of `run_cycles.py --review-file`).
      Walks the undecided tasks one by one and writes decision / reviewer / reason into the file after
      every answer (the file stays valid if you quit half-way). Then rerun the same run_cycles command.

  python scripts/review_cli.py extraction --profile configs/extraction/PROFILE.yaml [--run RUN_ID]
      Module 2 extraction review: the OPEN review tasks of the store (`medevolve.extraction review` does the
      same one task at a time from JSON files). Decisions go through `medevolve.extraction.review.decide`
      (revision-checked, mechanically validated); the runs continue with `run_live.py --mode live`.

Nothing here calls a model. Source text is shown as data.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

WIDTH = 100
BOLD, DIM, RESET, CYAN, YELLOW, GREEN, RED = "\033[1m", "\033[2m", "\033[0m", "\033[36m", "\033[33m", "\033[32m", "\033[31m"


def _color_ok() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text: str, style: str) -> str:
    return f"{style}{text}{RESET}" if _color_ok() else text


def wrap(text: str, indent: str = "    ") -> str:
    return "\n".join(textwrap.fill(line, WIDTH, initial_indent=indent, subsequent_indent=indent) or indent
                     for line in str(text).splitlines() or [""])


def ask(prompt: str, choices: str, default: str | None = None) -> str:
    """One key from `choices` (Enter = default)."""
    while True:
        try:
            raw = input(prompt).strip()
        except EOFError:
            return "q"
        if not raw and default:
            return default
        if raw and raw[0] in choices:
            return raw[0]
        print(f"  choose one of: {', '.join(choices)}")


def ask_text(prompt: str, default: str) -> str:
    try:
        raw = input(f"{prompt} [{default}]: ").strip()
    except EOFError:
        raw = ""
    return raw or default


# ------------------------------------------------------------------ Module 5: proposals


def _save(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def show_proposal(task: dict, index: int, total: int) -> None:
    print("\n" + "=" * WIDTH)
    print(c(f"[{index}/{total}] cycle {task['cycle']}  {task['action']}  risk {task['risk_level']}  "
            f"({task.get('change_type') or '-'})", BOLD))
    print(c(task["summary"], CYAN))
    if task.get("statement"):
        print(f"  statement: {task['statement']}")
    doc = task.get("document") or {}
    print(f"  document:  {doc.get('source_id')} [{doc.get('language')}] {doc.get('document_version_id')} "
          f"trust={doc.get('trust_tier')}")
    payload = task.get("payload") or {}
    keys = ("mapping_type", "target_uri", "term", "lang", "preferred_label", "predicate", "polarity", "modality",
            "statement_kind", "description_type", "relation", "agent_decision", "proposed_local_concept_id")
    shown = {k: payload[k] for k in keys if payload.get(k) not in (None, "", [])}
    if "text" in payload:
        shown["text"] = str(payload["text"])[:300]
    if shown:
        print("  payload:   " + json.dumps(shown, ensure_ascii=False))
    for ev in task.get("evidence") or []:
        print(c(f"  evidence {ev.get('evidence_id')}:", DIM))
        print(wrap(ev.get("context") or ev.get("quote") or "(span not found)", "      "))
    v = task.get("validation") or {}
    gates = ", ".join(f"{g['gate']}:{g['status']}" + (f"({','.join(g['codes'][:3])})" if g.get("codes") else "")
                      for g in v.get("gates", []))
    print(f"  validation: {v.get('decision')}  reasons={v.get('reasons')}")
    if gates:
        print(f"  gates:      {gates}")
    if v.get("judge"):
        print(f"  LLM judge:  {v['judge']['verdict']} cites {v['judge']['cited_evidence_ids']}")
    print(f"  why review: {', '.join(task.get('review_reasons') or [])}")
    if task.get("depends_on"):
        print(f"  depends on: {task['depends_on']}")


def review_proposals(args) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"{path} not found: run scripts/run_cycles.py ... --review-file {path} first")
        return 2
    data = json.loads(path.read_text(encoding="utf-8"))
    pending = [t for t in data.get("tasks", []) if t.get("decision") is None]
    decided = Counter(t["decision"] for t in data.get("tasks", []) if t.get("decision"))
    print(c(f"Review file {path}", BOLD))
    print(f"  {len(pending)} undecided task(s); already decided: {dict(decided) or 'none'}")
    by_action = Counter(t["action"] for t in pending)
    for action, n in by_action.most_common():
        reasons = Counter(r for t in pending if t["action"] == action for r in t.get("review_reasons") or [])
        print(f"    {action:<20} {n:>4}   review reasons: {dict(reasons.most_common(4))}")
    if not pending:
        print("Nothing to review: rerun the run_cycles command.")
        return 0
    reviewer = args.reviewer or ask_text("Reviewer ID", os.environ.get("USERNAME", "reviewer"))
    print(c("\nKeys: a = APPROVE, r = REJECT, d = DEFER, s = skip (leave undecided), "
            "b = bulk (same decision for every remaining task of this action), q = save and quit", DIM))
    pending.sort(key=lambda t: (t["cycle"], t["action"], t["summary"]))
    names = {"a": "APPROVE", "r": "REJECT", "d": "DEFER"}
    defaults = {"a": "evidence supports the proposal", "r": "not supported / wrong mapping",
                "d": "needs a domain expert"}
    bulk: dict[str, tuple[str, str]] = {}  # action -> (decision, reason)
    done = 0
    for i, task in enumerate(pending, start=1):
        if task["action"] in bulk:
            decision, reason = bulk[task["action"]]
        else:
            show_proposal(task, i, len(pending))
            key = ask("  decision [a/r/d/s/b/q]: ", "ardsbq")
            if key == "q":
                break
            if key == "s":
                continue
            if key == "b":
                key = ask(f"  bulk decision for ALL remaining {task['action']} tasks [a/r/d]: ", "ard")
                reason = ask_text("  reason", f"bulk: {defaults[key]}")
                bulk[task["action"]] = (names[key], reason)
                decision = names[key]
            else:
                decision, reason = names[key], ask_text("  reason", defaults[key])
        task.update(decision=decision, reviewer=reviewer, reason=reason)
        done += 1
        _save(path, data)
    left = sum(t.get("decision") is None for t in data["tasks"])
    print(f"\nSaved {path}: {done} decision(s) written, {left} task(s) still undecided.")
    print("Next: rerun the same scripts/run_cycles.py command (it replays from G_0 and applies the decisions).")
    return 0


# ------------------------------------------------------------------ Module 2: extraction review


def _draft_items(draft: dict) -> list[tuple[str, str, dict]]:
    items = []
    for m in draft.get("mentions", []):
        items.append(("mentions", f"M {m['mention_id']:<6} {m['entity_type']:<22} «{m['source']['quote']}»", m))
    for d in draft.get("descriptions", []):
        items.append(("descriptions", f"D {d['description_id']:<6} {d['description_type']} of {d['subject_mention_id']}: "
                      f"«{d['source']['quote'][:120]}»", d))
    for cl in draft.get("claims", []):
        items.append(("claims", f"C {cl['claim_id']:<6} {cl['subject_mention_id']} {cl['predicate']} "
                      f"{cl['object_mention_id']} ({cl['polarity']}, {cl['modality']}, {cl['statement_kind']})", cl))
    for link in draft.get("mention_links", []):
        items.append(("mention_links", f"L {link['link_id']:<6} {link['from_mention_id']} {link['link_type']} "
                      f"{link['to_mention_id']}", link))
    return items


def _drop(draft: dict, items: list, picks: set[int]) -> tuple[dict, list[str]]:
    """Remove the picked records; records that reference a removed mention go too (listed)."""
    draft = json.loads(json.dumps(draft))
    removed = {id(items[i][2]) for i in picks}
    gone_mentions = {items[i][2]["mention_id"] for i in picks if items[i][0] == "mentions"}
    dropped = [items[i][1] for i in sorted(picks)]
    out = {k: [] for k in ("mentions", "descriptions", "claims", "mention_links")}
    for kind, label, rec in items:
        refs = {rec.get(k) for k in ("subject_mention_id", "object_mention_id", "from_mention_id", "to_mention_id")}
        if id(rec) in removed:
            continue
        if kind != "mentions" and refs & gone_mentions:
            dropped.append(label + "   (references a removed mention)")
            continue
        out[kind].append(rec)
    draft.update(out)
    return draft, dropped


def review_extraction(args) -> int:
    from medevolve.extraction.config import load_profile
    from medevolve.extraction.errors import ExtractionError
    from medevolve.extraction.repository import ExtractionRepository
    from medevolve.extraction.review import ReviewDecision, decide, task_view
    from medevolve.ingestion.config import load_experiment
    from medevolve.ingestion.storage import ArtifactStore, State

    experiment = load_experiment(args.config)
    profile = load_profile(args.profile)
    state = State(experiment.state_db)
    repository = ExtractionRepository(state, ArtifactStore(experiment.artifact_root))
    try:
        sql = "SELECT task_id, run_id, reason FROM extraction_review_tasks WHERE status='OPEN'"
        params: tuple = ()
        if args.run:
            sql, params = sql + " AND run_id=?", (args.run,)
        tasks = state.rows(sql + " ORDER BY created_at", params)
        print(c(f"Module 2 extraction review: {len(tasks)} open task(s)", BOLD)
              + (f" in run {args.run}" if args.run else ""))
        for reason, n in Counter(t["reason"] for t in tasks).most_common():
            print(f"    {reason:<36} {n}")
        if not tasks:
            return 0
        actor = args.reviewer or ask_text("Reviewer ID", os.environ.get("USERNAME", "reviewer"))
        print(c("\nKeys: c = RETRY_WITH_CONTEXT (model re-asked with more context), a = CORRECT_EXTRACTION with the "
                "model's draft unchanged, x = drop some records then CORRECT_EXTRACTION, r = REJECT the unit, "
                "u = REQUEST_UPSTREAM_FIX, s = skip, q = quit", DIM))
        written = 0
        for i, row in enumerate(tasks, start=1):
            view = task_view(repository, row["task_id"], profile)
            report = view.get("report") or {}
            run = repository.run(view["run_id"])
            unit = state.one("SELECT payload FROM extraction_units WHERE unit_id=? AND run_id=?",
                             (view.get("unit_id"), view["run_id"])) if view.get("unit_id") else None
            print("\n" + "=" * WIDTH)
            print(c(f"[{i}/{len(tasks)}] {row['reason']}  run {view['run_id']} ({run['variant']})  "
                    f"version {run['document_version_id']}", BOLD))
            details = {k: v for k, v in report.items() if k not in ("candidate_uri", "context_uri", "unit_uri")}
            print(wrap("report: " + json.dumps(details, ensure_ascii=False)[:600], "  "))
            if unit:
                payload = json.loads(unit["payload"])
                print(c(f"  unit text ({' > '.join(payload.get('section_path') or [])}):", DIM))
                print(wrap(payload["text"][:1500], "      "))
            draft = view.get("draft")
            items = _draft_items(draft) if draft else []
            if draft:
                print(c(f"  model draft: {len(items)} record(s)", DIM) + (f", empty_reason={draft.get('empty_reason')}"
                                                                         if draft.get("empty_reason") else ""))
                for n, (_, label, _) in enumerate(items, start=1):
                    print(f"    {n:>3}. {label}")
            options = {k: v for k, v in (view.get("context_options") or {}).items() if v}
            if options:
                print(f"  context options: {', '.join(options)}")
            key = ask("  decision [c/a/x/r/u/s/q]: ", "caxrusq")
            if key == "q":
                break
            if key == "s":
                continue
            base = {"expected_revision": int(view["revision"]), "reviewed_artifact_hash": view["reviewed_artifact_hash"],
                    "actor": actor}
            try:
                if key == "c":
                    if not options:
                        print("  no context option for this unit; choose another decision next time")
                        continue
                    kinds = list(options)
                    pick = kinds[0] if len(kinds) == 1 else kinds[int(ask(
                        "  context " + " ".join(f"{n}={k}" for n, k in enumerate(kinds)) + ": ",
                        "".join(str(n) for n in range(len(kinds))))) ]
                    decision = ReviewDecision(**base, decision="RETRY_WITH_CONTEXT", context_kind=pick,
                                              block_ids=options[pick], reason=ask_text("  reason", f"retry with {pick}"))
                elif key in "ax":
                    if not draft:
                        print("  no draft to accept for this task")
                        continue
                    edited, dropped = draft, []
                    if key == "x":
                        raw = input("  numbers to drop (e.g. 2,5): ").replace(" ", "")
                        picks = {int(p) - 1 for p in raw.split(",") if p.isdigit() and 0 < int(p) <= len(items)}
                        edited, dropped = _drop(draft, items, picks)
                        for d in dropped:
                            print(c(f"    dropped: {d}", YELLOW))
                    default = "draft accepted unchanged" if key == "a" else f"dropped {len(dropped)} record(s)"
                    decision = ReviewDecision(**base, decision="CORRECT_EXTRACTION", draft=edited,
                                              reason=ask_text("  reason", default))
                elif key == "r":
                    decision = ReviewDecision(**base, decision="REJECT", reason=ask_text("  reason", "unit rejected"))
                else:
                    decision = ReviewDecision(**base, decision="REQUEST_UPSTREAM_FIX",
                                              reason=ask_text("  reason", "source text / parsing problem"))
                result = decide(repository, row["task_id"], decision, profile)
            except ExtractionError as exc:
                print(c(f"  refused: {exc.code} {json.dumps(getattr(exc, 'details', {}), ensure_ascii=False)[:400]}", RED))
                continue
            written += 1
            warn = result.get("warnings") or []
            print(c(f"  recorded {decision.decision}", GREEN) + (f"; warnings: {warn}" if warn else "")
                  + (f"; run {result['run_status']}" if result.get("run_status") else ""))
        print(f"\n{written} decision(s) recorded. Continue the runs with scripts/run_live.py --mode live ... "
              "(RETRY_WITH_CONTEXT calls the model again; CORRECT_EXTRACTION does not).")
        return 0
    finally:
        state.close()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("proposals", help="Module 5 review tasks in a run_cycles decision file")
    p.add_argument("file")
    p.add_argument("--reviewer")
    e = sub.add_parser("extraction", help="Module 2 open review tasks in the store")
    e.add_argument("--config", default="configs/experiment.yaml")
    e.add_argument("--profile", required=True)
    e.add_argument("--run")
    e.add_argument("--reviewer")
    args = parser.parse_args()
    return review_proposals(args) if args.command == "proposals" else review_extraction(args)


if __name__ == "__main__":
    raise SystemExit(main())
