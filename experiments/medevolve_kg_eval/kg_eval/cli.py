"""python -m kg_eval {claims,mapping,coverage} <step> [options]   (each level has --help)

Exit codes: 0 = done, 2 = stopped (request cap reached, or a provider refused a judge).
"""

from __future__ import annotations

import argparse
import importlib
import pkgutil
import sys
from types import ModuleType
from typing import Iterator

import kg_eval
from kg_eval.core.endpoints import load_config
from kg_eval.core.store import EvalVersionMismatch

EXPERIMENTS = ("claims", "mapping", "coverage")


def experiment_clis() -> Iterator[ModuleType]:
    """The `cli` module of each experiment: the published ones, then any other subpackage that has a `cli` with
    `register` (a local experiment kept out of the repository)."""
    local = sorted(m.name for m in pkgutil.iter_modules(kg_eval.__path__)
                   if m.ispkg and m.name not in (*EXPERIMENTS, "core"))
    for name in EXPERIMENTS:
        yield importlib.import_module(f"kg_eval.{name}.cli")
    for name in local:
        try:
            module = importlib.import_module(f"kg_eval.{name}.cli")
        except ModuleNotFoundError:
            continue
        if hasattr(module, "register"):
            yield module


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kg_eval", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    experiments = parser.add_subparsers(dest="experiment", required=True)
    for module in experiment_clis():
        module.register(experiments)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.config.exists():
        raise SystemExit(f"no config {args.config} (configs are not in the repository: see README.md)")
    config = load_config(args.config_cls, args.config)
    try:
        return args.func(args, config)
    except EvalVersionMismatch as exc:
        raise SystemExit(str(exc)) from exc


def run() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
