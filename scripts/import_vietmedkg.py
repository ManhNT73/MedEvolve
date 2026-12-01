"""Import VietMedKG as the local layer of G_0 (mapping: medevolve/evaluation/vietmedkg.py, docs/vietmedkg-import.md).

Usage:
  git clone https://github.com/HySonLab/VietMedKG   # or download data/data_translated.csv into data/vietmedkg/
  python scripts/import_vietmedkg.py --csv data/vietmedkg/data_translated.csv --out data/kg/vietmedkg_g0.local.json \
      [--commit 9fbbd52d…] [--limit N]

The output has no `mesh_records`: scripts/run_live.py --kg fills them from the MeSH release it loads.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.evaluation.vietmedkg import build_local_layer, read_rows  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", type=Path, default=ROOT / "data" / "vietmedkg" / "data_translated.csv")
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "kg" / "vietmedkg_g0.local.json")
    parser.add_argument("--mesh-snapshot-id", default="mesh-desc2026-supp2026")
    parser.add_argument("--commit", default="unknown", help="VietMedKG git commit the CSV comes from")
    parser.add_argument("--limit", type=int, help="first N rows only (tests / smoke)")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    rows = read_rows(args.csv)
    if args.limit:
        rows = rows[: args.limit]
    note = (f"G_0 local layer = VietMedKG (github.com/HySonLab/VietMedKG @ {args.commit}, {args.csv.name}, "
            f"{len(rows)} rows), imported {date.today().isoformat()} by scripts/import_vietmedkg.py; "
            "seed records, no MeSH mapping; mesh_records filled by run_live.py.")
    fixture, stats = build_local_layer(rows, source_name=args.csv.name, mesh_snapshot_id=args.mesh_snapshot_id,
                                       note=note)
    fixture["_import_stats"] = stats
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(fixture, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(stats, ensure_ascii=False, indent=1))
    print(f"wrote {args.out} ({args.out.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
