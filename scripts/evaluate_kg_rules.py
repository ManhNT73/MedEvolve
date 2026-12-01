"""Rule-based quality metrics of a KG update, no LLM (medevolve/evaluation/kg_rule_metrics.py).

Novelty, redundancy, ontology conformance (incl. relation domain/range), structural consistency,
evidence support, and inter-annotator agreement of existing judge labels.

Usage:
  python scripts/evaluate_kg_rules.py --run-dir out/vietmedkg_40links_20261130/pipeline \
      [--judgments out/triple_quality/v2_fix40/judgments.json] [--no-mesh] [--out DIR]

--run-dir fills the defaults (each can be overridden):
  --before  <dir>/local_layer_initial.json   G_0 local layer (falls back to kg_initial.json)
  --after   <dir>/local_layer.json           G_T local layer (falls back to kg_after.json)
  --stream  <dir>/stream.json                Module 2 evidence spans + document text (evidence support)
  --changes <dir>/kg_changes.json            commit log (evidence of the commits that created a concept)
--stream / --changes / --judgments take several files, for a G_0 → G_T that spans several runs (chained
KG: each run's --kg = the previous run's kg_after); judgments are merged per rater.
MeSH: the tree (domain/range of MeSH endpoints, hierarchy cycles, implied edges) and the record IDs come
from data/mesh/<desc>.xml (+ <supp>.xml) named by the fixture's mesh_snapshot_id, or --mesh-desc-xml /
--mesh-supp-xml; --no-mesh skips them (those checks are then reported as unverifiable).
Writes <out>/rule_metrics.json and <out>/rule_metrics.md (default out = <run-dir>/rule_metrics).
"""

from __future__ import annotations

import argparse
import gc
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.evaluation.kg_rule_metrics import (  # noqa: E402
    EvidenceIndex, Layer, MeshTree, Registry, concept_evidence_from_changes, evaluate, headline, load_mesh_tree,
    render_markdown)


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _first(*paths: Path | None) -> Path | None:
    return next((p for p in paths if p is not None and p.exists()), None)


def _log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--before", type=Path)
    parser.add_argument("--after", type=Path)
    parser.add_argument("--stream", type=Path, nargs="+")
    parser.add_argument("--changes", type=Path, nargs="+")
    parser.add_argument("--judgments", type=Path, nargs="*", default=[],
                        help="judgments.json of the claim precision evaluation (experiments/medevolve_kg_eval claims judge; "
                             "merged per rater; later files win per triple)")
    parser.add_argument("--relation-registry", type=Path, default=ROOT / "configs/extraction/relation_registry.v1.yaml")
    parser.add_argument("--entity-registry", type=Path, default=ROOT / "configs/extraction/entity_registry.v1.yaml")
    parser.add_argument("--mesh-desc-xml", type=Path)
    parser.add_argument("--mesh-supp-xml", type=Path)
    parser.add_argument("--no-mesh", action="store_true")
    parser.add_argument("--near-dup", type=float, nargs="+", default=[0.9, 0.8], help="trigram Jaccard thresholds")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    d = args.run_dir
    before = args.before or (d and _first(d / "local_layer_initial.json", d / "kg_initial.json"))
    after = args.after or (d and _first(d / "local_layer.json", d / "kg_after.json"))
    if before is None or after is None:
        parser.error("need --before and --after (or a --run-dir that has them)")
    streams = args.stream or ([p] if d and (p := _first(d / "stream.json")) else [])
    changes = args.changes or ([p] if d and (p := _first(d / "kg_changes.json")) else [])
    out = args.out or (d / "rule_metrics" if d else Path("out/rule_metrics"))

    _log(f"G_0 {before}")
    g0 = Layer.from_fixture(_read(before))
    _log(f"G_T {after}")
    gt = Layer.from_fixture(_read(after))
    gc.collect()
    registry = Registry.load(args.relation_registry, args.entity_registry)

    mesh = MeshTree()
    if not args.no_mesh:
        desc, supp = args.mesh_desc_xml, args.mesh_supp_xml
        snapshot = gt.mesh_snapshot_id or ""
        m = re.fullmatch(r"mesh-(desc\d+)(?:-(supp\d+))?", snapshot)
        if desc is None and m:
            desc = _first(ROOT / "data/mesh" / f"{m.group(1)}.xml")
            if supp is None and m.group(2):
                supp = _first(ROOT / "data/mesh" / f"{m.group(2)}.xml")
        if desc is not None:
            _log(f"MeSH tree {desc}" + (f" + {supp}" if supp else ""))
            mesh = load_mesh_tree(desc, supp)
            if supp is None and m and m.group(2):
                mesh.ids = None  # snapshot has SCRs but they were not loaded: do not call SCR IDs unknown
        else:
            _log(f"no MeSH XML for snapshot {snapshot!r}: MeSH tree checks unverifiable")

    evidence = node_evidence = None
    if streams:
        merged: dict = {"records": [], "extractions": []}
        for path in streams:
            _log(f"evidence {path}")
            data = _read(path)
            merged["records"] += data.get("records", [])
            merged["extractions"] += data.get("extractions", [])
        evidence = EvidenceIndex.from_stream(merged)
    if changes:
        node_evidence = concept_evidence_from_changes([c for path in changes for c in _read(path)])

    raters: dict = {}
    for path in args.judgments:
        for rater, rows in _read(path)["raters"].items():
            raters.setdefault(rater, {}).update(rows)

    _log("computing metrics")
    report = evaluate(g0, gt, registry=registry, mesh=mesh, evidence=evidence, node_evidence=node_evidence,
                      raters=raters or None, thresholds=tuple(sorted(args.near_dup, reverse=True)))
    report["inputs"] = {"before": str(before), "after": str(after), "streams": [str(p) for p in streams],
                        "changes": [str(p) for p in changes], "judgments": [str(p) for p in args.judgments],
                        "relation_registry": str(args.relation_registry), "entity_registry": str(args.entity_registry)}
    out.mkdir(parents=True, exist_ok=True)
    (out / "rule_metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / "rule_metrics.md").write_text(render_markdown(report), encoding="utf-8")
    for k, v in headline(report).items():
        print(f"{k:34s} {'—' if v is None else v}")
    _log(f"wrote {out / 'rule_metrics.json'} and rule_metrics.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
