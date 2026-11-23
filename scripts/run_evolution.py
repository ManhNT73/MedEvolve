"""Run Module 4 -> 5 -> 6 on JSON inputs standing in for modules 1–3, and apply to the KG.

Usage:
  python scripts/run_evolution.py \
      --kg tests/fixtures/enrichment/kg_snapshot.json \
      --batch tests/fixtures/enrichment/batch_demo.json \
      --upstream tests/fixtures/validation/upstream_demo.json \
      [--auto-accept-tier TIER_DEMO_TRUSTED] [--approve-all REVIEWER_ID] [--repeat 3] \
      [--evolution-policy configs/evolution_policy.yaml] [--out-kg out/kg_after.json]

Each round: Module 4 proposes on the current KG snapshot, Module 5 validates on the same snapshot,
Module 6 applies every `proposal.accepted`; a 409 (`kg.apply.conflict`) is revalidated on the new
snapshot and applied again; `kg.update.applied` wakes proposals blocked on the applied one
(dependency order). Rounds repeat until nothing changes. This is the event-driven deployment path;
`scripts/run_cycles.py` runs the paper's sequential cycle semantics. `--repeat` re-runs the whole
pipeline on the same inputs to show that the accepted graph and the event log do not change.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.domain.enums import ActorRole, ReviewDecision, ReviewTaskKind  # noqa: E402
from medevolve.domain.schemas import AlignmentResult, ExtractionResult  # noqa: E402
from medevolve.enrichment import EnrichmentService, load_policy_config  # noqa: E402
from medevolve.evolution import KGEvolutionService, load_evolution_config  # noqa: E402
from medevolve.persistence.graph_memory import InMemoryGraphStore  # noqa: E402
from medevolve.persistence.memory import (  # noqa: E402
    InMemoryAuditLog,
    InMemoryOutbox,
    InMemoryProcessedEvents,
    InMemoryProposalLedger,
    InMemoryReviewRepository,
    InMemoryUpdateEventRepository,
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
        (ExtractionResult.model_validate(i["extraction"]), [AlignmentResult.model_validate(a) for a in i["alignments"]])
        for i in data["items"]
    ]


class Run:
    def __init__(self, args: argparse.Namespace):
        config = load_validation_config(args.policy)
        if args.auto_accept_tier:
            config = ValidationPolicyConfig.model_validate(
                {**config.model_dump(mode="json"), "enable_auto_accept": True,
                 "auto_accept_trust_tiers": args.auto_accept_tier})
        self.validation_config = config
        self.enrichment_config = load_policy_config(args.enrichment_policy)
        self.graph = InMemoryGraphStore.from_json_file(args.kg)
        self.upstream = InMemoryUpstreamStore.from_json_file(args.upstream)
        self.ledger, self.outbox, self.processed = InMemoryProposalLedger(), InMemoryOutbox(), InMemoryProcessedEvents()
        self.validations, self.reviews, self.audit = (
            InMemoryValidationRepository(), InMemoryReviewRepository(), InMemoryAuditLog())
        self.events = InMemoryUpdateEventRepository()
        self.judge = build_judge(config.judge)
        self.evolution = KGEvolutionService(
            graph=self.graph, ledger=self.ledger, upstream=self.upstream, validations=self.validations,
            reviews=self.reviews, audit=self.audit, events=self.events, outbox=self.outbox, processed=self.processed,
            config=load_evolution_config(args.evolution_policy))
        self.reviewer = ReviewService(ledger=self.ledger, validations=self.validations, reviews=self.reviews,
                                      audit=self.audit, outbox=self.outbox)
        self.batch = _load_batch(args.batch)
        for extraction, alignments in self.batch:
            self.upstream.add_extraction(extraction)
            for a in alignments:
                self.upstream.add_alignment(a)
        self.approve_as = args.approve_all
        self._cursor = 0

    def validator(self) -> ValidationService:
        return ValidationService(
            kg=self.graph.snapshot(), ledger=self.ledger, upstream=self.upstream, validations=self.validations,
            reviews=self.reviews, audit=self.audit, outbox=self.outbox, processed=self.processed,
            config=self.validation_config, judge=self.judge)

    def _new_events(self) -> list[dict]:
        out = [e["payload"] for e in self.outbox.events[self._cursor:]]
        self._cursor = len(self.outbox.events)
        return out

    def round(self) -> int:
        """One pass of 4 -> 5 -> (review) -> 6 on the current snapshot. Returns the number of commits."""
        before = self.graph.revision
        snapshot = self.graph.snapshot()
        enrichment = EnrichmentService(snapshot, self.ledger, self.outbox, config=self.enrichment_config)
        for extraction, alignments in self.batch:
            enrichment.propose(extraction, alignments)
        validator = self.validator()
        for event in self._new_events():
            if event["event_type"] == "proposal.created":
                validator.handle_proposal_created(event)
        self._approve_all()
        pending = [e for e in self.outbox.events if e["event_type"] == "proposal.accepted"]
        while True:
            progressed = False
            for e in pending:
                out = self.evolution.handle_proposal_accepted(e["payload"])
                if out is None:
                    continue
                progressed = True
                p = self.ledger.get(out.proposal_id)
                print(f"  apply {p.action.value:<19} {out.outcome.value:<16} r{out.current_kg_revision} "
                      f"{','.join(out.codes) or ''}")
            conflicts = [e["payload"] for e in self.outbox.events if e["event_type"] == "kg.apply.conflict"
                         and not self.processed.is_processed("demo.conflicts", e["payload"]["event_id"])]
            if conflicts:
                validator = self.validator()
                for c in conflicts:
                    self.processed.mark_processed("demo.conflicts", c["event_id"])
                    validator.validate(c["proposal_id"], reason="apply.409")
            # Dependency order: an applied CREATE wakes the proposals blocked on it (kg.update.applied).
            applied = [e["payload"] for e in self.outbox.events if e["event_type"] == "kg.update.applied"
                       and self.processed.mark_processed("demo.update_applied", e["payload"]["event_id"])]
            woken = []
            if applied:
                validator = self.validator()
                for a in applied:
                    woken += validator.handle_update_applied(a)
                self._approve_all()
            pending = [e for e in self.outbox.events if e["event_type"] == "proposal.accepted"]
            if not progressed and not conflicts and not woken:
                break
        return self.graph.revision - before

    def _approve_all(self) -> None:
        if not self.approve_as:
            return
        for task in self.reviewer.queue():
            if task.kind is ReviewTaskKind.PRE_APPLY:
                self.reviewer.decide(task.review_task_id, reviewer_id=self.approve_as,
                                     role=ActorRole.CLINICAL_REVIEWER, decision=ReviewDecision.APPROVE,
                                     reason="demo: approve all")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kg", type=Path, required=True)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "validation_policy.yaml")
    parser.add_argument("--enrichment-policy", type=Path, default=ROOT / "configs" / "enrichment_policy.yaml")
    parser.add_argument("--evolution-policy", type=Path, default=ROOT / "configs" / "evolution_policy.yaml")
    parser.add_argument("--auto-accept-tier", action="append", default=[])
    parser.add_argument("--approve-all", metavar="REVIEWER_ID")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--max-rounds", type=int, default=5)
    parser.add_argument("--out-kg", type=Path, help="write the accepted graph as a KG snapshot fixture")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    run = Run(args)
    print(f"KG r{run.graph.revision} | MeSH {run.graph.mesh_snapshot_id} | auto-accept="
          f"{'on ' + str(args.auto_accept_tier) if args.auto_accept_tier else 'off'} | "
          f"approve-all={args.approve_all or '-'}\n")
    for attempt in range(1, args.repeat + 1):
        print(f"=== pipeline run {attempt} ===")
        for n in range(1, args.max_rounds + 1):
            print(f" round {n} (KG r{run.graph.revision})")
            if run.round() == 0:
                break
        print()

    print("proposal status:", dict(sorted(Counter(p.status.value for p in run.ledger.all()).items())))
    print("update events:", dict(sorted(Counter(f"{e.kind.value}:{e.action}" for e in run.events.all()).items())))
    print("outbox:", dict(sorted(Counter(e["event_type"] for e in run.outbox.events).items())))
    kg = run.graph.to_fixture()
    print(f"KG r{run.graph.revision}: {len(kg['local_concepts'])} local concepts, {len(kg['lexical_terms'])} terms, "
          f"{len(kg['descriptions'])} descriptions, {len(kg['claims'])} claims")
    if args.out_kg:
        args.out_kg.parent.mkdir(parents=True, exist_ok=True)
        args.out_kg.write_text(json.dumps(kg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.out_kg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
