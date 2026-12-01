"""KG before / after one run of scripts/run_live.py (medevolve/evaluation/kg_diff.py).

Usage:
  python scripts/diff_kg.py --dir out/vietmedkg_10links_20261128 [--title "..."]

Reads <dir>/local_layer_initial.json (G_0 local layer; falls back to kg_initial.json), local_layer.json,
kg_changes.json (commit log), alignments.json, and document URLs from --state-db; writes <dir>/kg_diff.json and kg_diff.md.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.evaluation.kg_diff import (  # noqa: E402
    diff_local_layers, render_markdown, seed_coverage, split_candidate_seeds)


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--title", default="KG before / after")
    parser.add_argument("--state-db", type=Path, default=ROOT / "data" / "state.sqlite",
                        help="Module 1 store (read-only): document version -> URL")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    d = args.dir
    before_path = d / "local_layer_initial.json"
    before = _read(before_path if before_path.exists() else d / "kg_initial.json")
    before.pop("mesh_records", None)
    after = _read(d / "local_layer.json")
    changes = [split_candidate_seeds(c) for c in _read(d / "kg_changes.json")] if (d / "kg_changes.json").exists() else []
    alignments = _read(d / "alignments.json") if (d / "alignments.json").exists() else []
    documents: dict[str, str] = {}
    if args.state_db.exists():
        db = sqlite3.connect(f"file:{args.state_db.as_posix()}?mode=ro", uri=True)
        documents = {v: url for v, url in db.execute(
            "SELECT v.document_version_id, d.canonical_url FROM document_versions v JOIN documents d USING (document_id)")}
        db.close()
    diff = diff_local_layers(before, after)
    coverage = seed_coverage(alignments, {c["local_concept_id"] for c in before.get("local_concepts", [])})
    (d / "kg_diff.json").write_text(json.dumps({"summary": diff["summary"], "coverage": coverage, "diff": diff["sections"]},
                                               ensure_ascii=False, indent=1), encoding="utf-8")
    md = render_markdown(diff, changes, coverage, documents, title=args.title)
    (d / "kg_diff.md").write_text(md, encoding="utf-8")
    print(json.dumps({"summary": diff["summary"], "coverage": coverage["total"]}, ensure_ascii=False, indent=1))
    print(f"wrote {d / 'kg_diff.json'}, {d / 'kg_diff.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
