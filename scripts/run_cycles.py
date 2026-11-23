"""Replay a record stream over update cycles t = 1..T (paper §2) for one configuration.

Usage:
  python scripts/run_cycles.py --stream tests/fixtures/cycles/stream_demo.json \
      --kg tests/fixtures/enrichment/kg_snapshot.json --variant full \
      --auto-accept-tier TIER_DEMO_TRUSTED --review approve-all [--cycles 3] [--out out/cycles_full]

Variants (same records, cycles, MeSH release):
  full           Module 3 alignments from the stream, all validation gates, review between cycles
  wo_alignment   exact lexical matching instead of Module 3 (needs the MeSH release: --mesh, default =
                 the MeSH records of --kg)
  wo_validation  structural checks only (no source reliability / judge / corroboration / human review)

`--review approve-all` stands in for reviewers acting between cycles (demo only, not a clinical
judgement); `none` leaves deferred proposals pending. Outputs (with --out): reports.json (per cycle,
per step: graph version (t, j), Δ+/Δ-, codes), metrics.json (N_con, N_rel, A_align), kg_after.json,
relations.json (accepted relations with their quoted evidence, input of the blinded review).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.enrichment import load_policy_config  # noqa: E402
from medevolve.evaluation import Variant, accepted_relations, run_experiment  # noqa: E402
from medevolve.evolution import load_evolution_config  # noqa: E402
from medevolve.mesh import load_mesh_json  # noqa: E402
from medevolve.orchestration import approve_all  # noqa: E402
from medevolve.orchestration.stream import load_stream  # noqa: E402
from medevolve.validation import ValidationPolicyConfig, load_validation_config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stream", type=Path, required=True)
    parser.add_argument("--kg", type=Path, required=True, help="KG snapshot fixture: M (+ optional seed layer)")
    parser.add_argument("--variant", choices=[v.value for v in Variant], default=Variant.FULL.value)
    parser.add_argument("--mesh", type=Path, help="MeSH release for wo_alignment (default: MeSH records of --kg)")
    parser.add_argument("--cycles", type=int, help="split the stream into N cycles (default: the stream's cycles)")
    parser.add_argument("--review", choices=["none", "approve-all"], default="none")
    parser.add_argument("--auto-accept-tier", action="append", default=[])
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "validation_policy.yaml")
    parser.add_argument("--enrichment-policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--evolution-policy", type=Path, default=ROOT / "configs" / "evolution_policy.yaml")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    variant = Variant(args.variant)
    stream = load_stream(args.stream)
    validation = load_validation_config(args.policy)
    if args.auto_accept_tier:
        validation = ValidationPolicyConfig.model_validate(
            {**validation.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": args.auto_accept_tier})
    kg_data = json.loads(args.kg.read_text(encoding="utf-8"))
    print(f"variant={variant.value} | KG r{kg_data['revision']} | MeSH {kg_data['mesh_snapshot_id']} | "
          f"review={args.review}", end="\n\n")

    def show(report, decided) -> None:
        print(f"cycle {report.cycle}: {json.dumps(report.summary(), ensure_ascii=False)}")
        for d in report.duplicates:
            print(f"  duplicate {d['record_id']} = copy of {d['copy_of']} ({d['reason']})")
        for old, new in report.superseded:
            print(f"  revision  {new} supersedes {old}")
        for step in report.steps:
            version = f"({step.graph_version[0]},{step.graph_version[1]})" if step.graph_version else "     "
            print(f"  {version} {step.action:<19} {step.outcome:<15} {step.delta or ''} {','.join(step.codes[:3])}")
        if report.blocked:
            print(f"  blocked (waiting for a dependency): {len(report.blocked)}")
        if args.review == "approve-all":
            print(f"  reviewers: {len(decided)} task(s) approved between cycles")
        print()

    run = run_experiment(
        stream, kg_data, variant, validation_config=validation,
        enrichment_config=load_policy_config(args.enrichment_policy),
        evolution_config=load_evolution_config(args.evolution_policy),
        review=approve_all if args.review == "approve-all" else None, reviewer_id="demo_reviewer",
        n_cycles=args.cycles, mesh=load_mesh_json(args.mesh) if args.mesh else None, on_cycle=show,
    )
    runner, metrics, graph, upstream = run.runner, run.metrics, run.runner.graph, run.runner.upstream
    print("metrics:", json.dumps({k: v for k, v in metrics.items() if k != "cycles"}, ensure_ascii=False))
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "reports.json").write_text(json.dumps([asdict(r) for r in runner.reports], ensure_ascii=False,
                                                          indent=2, default=str) + "\n", encoding="utf-8")
        (args.out / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "kg_after.json").write_text(json.dumps(graph.to_fixture(), ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8")
        (args.out / "relations.json").write_text(json.dumps(accepted_relations(graph.state, upstream),
                                                            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
