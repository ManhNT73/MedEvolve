"""Command-line plumbing shared by the three evaluations: request cap and ledger, the log of malformed
answers, judge selection, and the per-judge loop.

Every step writes into its --out directory: `llm_requests.json` (the request ledger, one cap across all steps
of the run), `rejects.jsonl` (malformed answers, which are not cached), and the step's own files.
Exit codes: 0 = done, 2 = stopped (request cap reached, or a provider refused a judge).
"""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

from kg_eval import CONFIG_DIR, EXPERIMENT_DIR, REPO_ROOT
from kg_eval.core.endpoints import JudgeEndpoint, capped_client, load_dotenv
from kg_eval.core.model import FatalJudgeError, JudgeRefused
from medevolve.llm import ChatClient


def add_step(steps: argparse._SubParsersAction, name: str, func: Callable[..., int], config_cls: type,
             config_name: str, help: str) -> argparse.ArgumentParser:
    """A step of an experiment: `--config` (default configs/<config_name>.yaml of the experiment) and `--out`."""
    p = steps.add_parser(name, help=help, description=help)
    p.add_argument("--config", type=Path, default=CONFIG_DIR / f"{config_name}.yaml")
    p.add_argument("--out", type=Path, required=True, help="run directory (all files of the evaluation)")
    p.set_defaults(func=func, config_cls=config_cls)
    return p


def add_request_args(p: argparse.ArgumentParser, *, judges: bool = True) -> None:
    p.add_argument("--max-requests", type=int, help="cap on model requests (ledger <out>/llm_requests.json)")
    p.add_argument("--dry-run", action="store_true", help="count the requests, send nothing (no key needed)")
    p.add_argument("--workers", type=int, default=1, help="parallel calls (same results, faster)")
    if judges:
        p.add_argument("--judges", nargs="+", help="only these judge names")


def select_judges(configured: list[JudgeEndpoint], names: Iterable[str] | None) -> list[JudgeEndpoint]:
    if not names:
        return list(configured)
    names = list(names)
    unknown = sorted(set(names) - {j.name for j in configured})
    if unknown:
        raise SystemExit(f"unknown judge {unknown}; configured: {[j.name for j in configured]}")
    return [j for j in configured if j.name in names]


class Run:
    """One step on one output directory."""

    def __init__(self, out: Path, args: argparse.Namespace):
        self.out = out
        self.max_requests: int | None = getattr(args, "max_requests", None)
        self.dry_run: bool = getattr(args, "dry_run", False)
        self.workers: int = getattr(args, "workers", 1)
        self.ledger = out / "llm_requests.json"
        self._lock = threading.Lock()

    def go_live(self) -> bool:
        """False after a dry run (the plan was printed). Else requires --max-requests and loads the keys from
        the experiment's .env, then the repository's (variables already set win)."""
        if self.dry_run:
            return False
        if self.max_requests is None:
            raise SystemExit("--max-requests is required (or use --dry-run)")
        load_dotenv(EXPERIMENT_DIR / ".env", REPO_ROOT / ".env")
        return True

    def client(self, endpoint: JudgeEndpoint, needed: bool = True) -> ChatClient | None:
        """A capped client, or None when every call is cached (then no key is needed)."""
        if not needed:
            return None
        assert self.max_requests is not None, "call go_live() first"
        return capped_client(endpoint, max_requests=self.max_requests, ledger=self.ledger)

    def log_reject(self, entry: dict[str, Any]) -> None:
        """Malformed answers are not cached: keep them for diagnosis (called from worker threads)."""
        with self._lock:
            self.out.mkdir(parents=True, exist_ok=True)
            with (self.out / "rejects.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def requests_used(self) -> int:
        return len(json.loads(self.ledger.read_text(encoding="utf-8"))["calls"]) if self.ledger.exists() else 0


def guarded(endpoint: JudgeEndpoint, work: Callable[[], Any], log: Callable[[str], None] = print) -> str:
    """'done', 'refused' (the provider refused this judge: send it nothing more) or 'stopped' (request cap)."""
    try:
        work()
        return "done"
    except JudgeRefused as exc:
        log(f"  {endpoint.name}: refused by the provider ({exc}); no further request to it")
        return "refused"
    except FatalJudgeError as exc:
        log(f"STOPPED at judge {endpoint.name}: {exc}")
        return "stopped"


def run_judges(judges: list[JudgeEndpoint], work: Callable[[JudgeEndpoint], Any]) -> int:
    """work(endpoint) for each judge; a refused judge does not stop the others, the request cap stops all.
    Returns the exit code."""
    status = 0
    for endpoint in judges:
        outcome = guarded(endpoint, lambda: work(endpoint))
        if outcome == "stopped":
            return 2
        if outcome == "refused":
            status = 2
    return status
