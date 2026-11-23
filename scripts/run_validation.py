"""Run Module 4 then Module 5 on JSON inputs standing in for modules 1–3.

Usage:
  python scripts/run_validation.py \
      --kg tests/fixtures/enrichment/kg_snapshot.json \
      --batch tests/fixtures/enrichment/batch_demo.json \
      --upstream tests/fixtures/validation/upstream_demo.json \
      [--policy configs/validation_policy.yaml] [--auto-accept-tier TIER_DEMO_TRUSTED] \
      [--approve-all REVIEWER_ID] [--repeat 2] [--out out/validation.jsonl]

`--upstream` holds what modules 1–3 persisted besides the batch: sources, document
versions and chunk texts. Without `--auto-accept-tier` the YAML policy applies as is
(auto-accept off, §16.3), so every KG-changing proposal waits for review.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.domain.enums import ActorRole, ReviewDecision  # noqa: E402
from medevolve.domain.schemas import AlignmentResult, ExtractionResult  # noqa: E402
from medevolve.enrichment import EnrichmentService, load_policy_config  # noqa: E402
from medevolve.persistence.memory import (  # noqa: E402
    InMemoryAuditLog,
    InMemoryKGSnapshot,
    InMemoryOutbox,
    InMemoryProcessedEvents,
    InMemoryProposalLedger,
    InMemoryReviewRepository,
    InMemoryUpstreamStore,
    InMemoryValidationRepository,
)
from medevolve.validation import (  # noqa: E402
    ReviewService,
    ValidationPolicyConfig,
    ValidationService,
    build_judge,
    load_validation_config,
)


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
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "validation_policy.yaml")
    parser.add_argument("--enrichment-policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--auto-accept-tier", action="append", default=[],
                        help="enable auto-accept and trust this source tier (demo only)")
    parser.add_argument("--approve-all", metavar="REVIEWER_ID", help="approve every open pre-apply review task")
    parser.add_argument("--repeat", type=int, default=1, help="re-run the whole batch N times (idempotency check)")
    parser.add_argument("--out", type=Path, help="write all validation results as JSONL")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = load_validation_config(args.policy)
    if args.auto_accept_tier:
        config = ValidationPolicyConfig.model_validate(
            {**config.model_dump(mode="json"), "enable_auto_accept": True, "auto_accept_trust_tiers": args.auto_accept_tier}
        )
    kg = InMemoryKGSnapshot.from_json_file(args.kg)
    upstream = InMemoryUpstreamStore.from_json_file(args.upstream)
    ledger, outbox = InMemoryProposalLedger(), InMemoryOutbox()
    validations, reviews, audit = InMemoryValidationRepository(), InMemoryReviewRepository(), InMemoryAuditLog()
    enrichment = EnrichmentService(kg, ledger, outbox, config=load_policy_config(args.enrichment_policy))
    validator = ValidationService(
        kg=kg, ledger=ledger, upstream=upstream, validations=validations, reviews=reviews, audit=audit,
        outbox=outbox, processed=InMemoryProcessedEvents(), config=config, judge=build_judge(config.judge),
    )
    reviewer = ReviewService(ledger=ledger, validations=validations, reviews=reviews, audit=audit, outbox=outbox)
    batch = _load_batch(args.batch)
    for extraction, alignments in batch:
        upstream.add_extraction(extraction)
        for a in alignments:
            upstream.add_alignment(a)

    print(f"KG r{kg.revision} | MeSH {kg.mesh_snapshot_id} | {config.policy_version} | "
          f"auto-accept={'on ' + str(config.auto_accept_trust_tiers) if config.enable_auto_accept else 'off'} | "
          f"judge={validator.judge.name}\n")
    for attempt in range(1, args.repeat + 1):
        print(f"=== run {attempt} ===")
        for extraction, alignments in batch:
            enrichment.propose(extraction, alignments)
        handled = 0
        for event in [e["payload"] for e in outbox.events if e["event_type"] == "proposal.created"]:
            out = validator.handle_proposal_created(event)
            if out is None:
                continue
            handled += 1
            p, r = out.proposal, out.result
            why = ",".join(r.review_reasons if r.review_required else r.reasons) or "-"
            print(f"  {p.action.value:<19} {_short(p.subject_ref):<34} -> {p.status.value:<20} "
                  f"risk={r.risk_level.value:<6} judge={r.judge.verdict.value if r.judge else '-':<8} why={why}")
        print(f"  validated {handled} proposal(s)\n")

    if args.approve_all:
        for task in reviewer.queue():
            if task.kind.value == "PRE_APPLY":
                reviewer.decide(task.review_task_id, reviewer_id=args.approve_all, role=ActorRole.CLINICAL_REVIEWER,
                                decision=ReviewDecision.APPROVE, reason="demo: approve all")
        print(f"approved all open pre-apply tasks as {args.approve_all}\n")

    print("proposal status:", dict(sorted(Counter(p.status.value for p in ledger.all()).items())))
    print("outbox:", dict(sorted(Counter(e["event_type"] for e in outbox.events).items())))
    print(f"validation runs: {len(validations)} | review tasks open: {len(reviewer.queue())} | "
          f"audit entries: {len(audit.entries)}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("w", encoding="utf-8") as fh:
            for r in validations.all():
                fh.write(r.model_dump_json() + "\n")
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
