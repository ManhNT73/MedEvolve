"""Evaluate Module 3 on gold rows (§17.2 format) with the §17.4 entity-alignment metrics.

Usage:
  python scripts/evaluate_alignment.py \
      --gold tests/fixtures/alignment/gold_dev.json \
      --mesh tests/fixtures/alignment/mesh_snapshot.json \
      --kg tests/fixtures/alignment/kg_snapshot.json \
      [--policy configs/alignment_policy.yaml] [--out out/alignment_eval.json] [--show-errors]

Run once with `adjudication.kind: rule` (B3) and once with `llm_agent` (B4) on the same gold,
MeSH snapshot and KG revision to compare them (§17.3). Synthetic author labels only test the
pipeline; report quality only on expert-adjudicated gold.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.alignment import AlignmentService, load_alignment_config  # noqa: E402
from medevolve.alignment.evaluation import evaluate, load_gold, run_gold  # noqa: E402
from medevolve.mesh import load_mesh_json  # noqa: E402
from medevolve.persistence.memory import InMemoryAlignmentRepository, InMemoryKGSnapshot, InMemoryOutbox  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--mesh", type=Path, required=True)
    parser.add_argument("--kg", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "alignment_policy.yaml")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--show-errors", action="store_true")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = load_alignment_config(args.policy)
    mesh = load_mesh_json(args.mesh)
    kg = InMemoryKGSnapshot.from_json_file(args.kg)
    service = AlignmentService(mesh, kg, InMemoryAlignmentRepository(), InMemoryOutbox(), config=config)
    rows = load_gold(json.loads(args.gold.read_text(encoding="utf-8")))
    pairs, failed = run_gold(service, rows)
    report = {
        "policy_version": config.policy_version,
        "adjudicator": service.adjudicator.identity(),
        "retrieval_methods": service.index.active_methods,
        "mesh_snapshot_id": mesh.snapshot_id,
        "mesh_source_digest": mesh.manifest.source_digest,
        "kg_revision": kg.revision,
        "failed_rows": failed,
        "metrics": evaluate(pairs),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.show_errors:
        print("\nrows where the label differs from gold:")
        for gold, pred in pairs:
            if gold.gold_mapping_type is not pred.mapping_type or gold.gold_mesh_uri != pred.selected_target_uri:
                print(f"  {gold.instance_id} {gold.entity_mention!r}: gold {gold.gold_mapping_type.value} "
                      f"{gold.gold_mesh_uri} | pred {pred.mapping_type.value} {pred.selected_target_uri} "
                      f"{','.join(pred.reason_codes)}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
