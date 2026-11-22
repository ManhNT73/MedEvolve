"""Run Module 4 on JSON inputs standing in for modules 1–3.

Usage:
  python scripts/run_enrichment.py \
      --kg tests/fixtures/enrichment/kg_snapshot.json \
      --batch tests/fixtures/enrichment/batch_demo.json \
      [--policy configs/enrichment_policy.yaml] [--out out/proposals.jsonl] [--repeat 2]

Batch file: {"items": [{"extraction": <ExtractionResult>, "alignments": [<AlignmentResult>, ...]}, ...]}
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from medevolve.domain.schemas import AlignmentResult, ExtractionResult  # noqa: E402
from medevolve.enrichment import EnrichmentService, load_policy_config  # noqa: E402
from medevolve.persistence.memory import InMemoryKGSnapshot, InMemoryOutbox, InMemoryProposalLedger  # noqa: E402


def _load_batch(path: Path) -> list[tuple[ExtractionResult, list[AlignmentResult]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        (
            ExtractionResult.model_validate(item["extraction"]),
            [AlignmentResult.model_validate(a) for a in item.get("alignments", [])],
        )
        for item in data["items"]
    ]


def _short(ref) -> str:
    return "-" if ref is None else f"{ref.kind.value}:{ref.id}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kg", type=Path, required=True)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--out", type=Path, help="write all ledger proposals as JSONL")
    parser.add_argument("--repeat", type=int, default=1, help="re-run the same batch N times (idempotency check)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = load_policy_config(args.policy)
    kg = InMemoryKGSnapshot.from_json_file(args.kg)
    ledger, outbox = InMemoryProposalLedger(), InMemoryOutbox()
    service = EnrichmentService(kg, ledger, outbox, config=config)
    batch = _load_batch(args.batch)

    print(f"KG r{kg.revision} | MeSH {kg.mesh_snapshot_id} | policy {config.policy_version}\n")
    for attempt in range(1, args.repeat + 1):
        print(f"=== run {attempt} ===")
        for extraction, alignments in batch:
            result = service.propose(extraction, alignments)
            print(
                f"[{extraction.extraction_run_id}] new={len(result.new_proposals)} "
                f"replayed={len(result.replayed_proposals)} pending={len(result.pending_items)}"
            )
            for p in result.new_proposals:
                flags = ",".join(p.review_flags) or "-"
                reasons = ",".join(p.decision_trace.reason_codes)
                deps = f" depends_on={[d[:8] for d in p.depends_on]}" if p.depends_on else ""
                print(
                    f"  {p.action.value:<19} {_short(p.subject_ref):<34} -> {_short(p.target_ref):<36} "
                    f"risk={p.risk_hint.value:<6} flags={flags} reasons={reasons}{deps}"
                )
            for item in result.pending_items:
                print(f"  PENDING {item.item_kind} {item.item_id}: {item.reason}")
        print()

    counts = Counter(p.action.value for p in ledger.all())
    print(f"ledger: {len(ledger)} proposals {dict(sorted(counts.items()))}")
    print(f"outbox: {len(outbox.events)} proposal.created events")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("w", encoding="utf-8") as fh:
            for p in ledger.all():
                fh.write(p.model_dump_json() + "\n")
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
