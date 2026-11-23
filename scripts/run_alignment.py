"""Run Module 3 (alignment) on JSON inputs standing in for Module 2, optionally followed by Module 4.

Usage:
  python scripts/run_alignment.py \
      --mesh tests/fixtures/alignment/mesh_snapshot.json \
      --kg tests/fixtures/alignment/kg_snapshot.json \
      --batch tests/fixtures/alignment/batch_demo.json \
      [--policy configs/alignment_policy.yaml] [--out out/alignments.jsonl] [--repeat 2] [--enrich]

  # Module 2 ExtractionResult 2.0 (document level) instead of a batch:
  python scripts/run_alignment.py --mesh ... --kg ... --m2-result result.json [--document-text normalized.txt]

  # NLM release XML instead of a JSON snapshot:
  python scripts/run_alignment.py --mesh-desc-xml desc2026.xml [--mesh-supp-xml supp2026.xml] \
      --mesh-snapshot-id mesh-2026-... --kg kg.json --batch ...

Batch file: {"items": [{"extraction": <ExtractionResult 1.0>, "chunk_text": "<normalized chunk text>"}, ...]}
`--enrich` feeds the alignments of a 1.0 batch to Module 4 (the shape Module 4 consumes).
With `adjudication.kind: llm_agent` in the policy, OPENROUTER_API_KEY must be set.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.alignment import AlignmentService, load_alignment_config  # noqa: E402
from medevolve.domain.schemas import ExtractionResult  # noqa: E402
from medevolve.mesh import kg_mesh_records, load_mesh_json, load_nlm_xml  # noqa: E402
from medevolve.persistence.memory import (  # noqa: E402
    InMemoryAlignmentRepository,
    InMemoryKGSnapshot,
    InMemoryOutbox,
    InMemoryProposalLedger,
)


def _load_mesh(args):
    if args.mesh_desc_xml:
        if not args.mesh_snapshot_id:
            raise SystemExit("--mesh-snapshot-id is required with --mesh-desc-xml")
        return load_nlm_xml(args.mesh_desc_xml, args.mesh_supp_xml, mesh_snapshot_id=args.mesh_snapshot_id)
    if not args.mesh:
        raise SystemExit("give --mesh or --mesh-desc-xml")
    return load_mesh_json(args.mesh)


def _print_result(r) -> None:
    target = r.selected_target_uri or "-"
    flags = "REVIEW" if r.requires_review else "-"
    print(f"  {r.mention_id:<10} {r.mapping_type.value:<9} {target:<34} {r.alignment_status.value:<11} {flags:<6} "
          f"{','.join(r.reason_codes)}")
    for c in r.candidates[:3]:
        print(f"      cand {c.target_uri:<34} {c.semantic_relation.value:<8} via {c.method:<11} "
              f"rrf={c.retrieval_score} '{c.matched_surface}'")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mesh", type=Path)
    parser.add_argument("--mesh-desc-xml", type=Path)
    parser.add_argument("--mesh-supp-xml", type=Path)
    parser.add_argument("--mesh-snapshot-id")
    parser.add_argument("--kg", type=Path, help="KG snapshot JSON; default: projection of the MeSH snapshot, revision 1")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--batch", type=Path)
    group.add_argument("--m2-result", type=Path)
    parser.add_argument("--document-text", type=Path, help="normalized document text for --m2-result")
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "alignment_policy.yaml")
    parser.add_argument("--out", type=Path, help="write the alignment run records as JSONL")
    parser.add_argument("--repeat", type=int, default=1, help="re-run the same input N times (idempotency check)")
    parser.add_argument("--enrich", action="store_true", help="run Module 4 on the alignments (1.0 batch only)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = load_alignment_config(args.policy)
    mesh = _load_mesh(args)
    if args.kg:
        kg = InMemoryKGSnapshot.from_json_file(args.kg)
    else:
        kg = InMemoryKGSnapshot({"revision": 1, "mesh_snapshot_id": mesh.snapshot_id, "mesh_records": kg_mesh_records(mesh)})
    repository, outbox = InMemoryAlignmentRepository(), InMemoryOutbox()
    service = AlignmentService(mesh, kg, repository, outbox, config=config)

    print(f"MeSH {mesh.snapshot_id} ({len(mesh)} records, digest {mesh.manifest.source_digest[:12]}) | "
          f"KG r{kg.revision} | policy {config.policy_version} | adjudicator {config.adjudication.kind} | "
          f"retrieval {service.index.active_methods}\n")

    items: list[tuple[ExtractionResult, str | None]] = []
    if args.batch:
        data = json.loads(args.batch.read_text(encoding="utf-8"))
        items = [(ExtractionResult.model_validate(i["extraction"]), i.get("chunk_text")) for i in data["items"]]

    batches = []
    for attempt in range(1, args.repeat + 1):
        print(f"=== run {attempt} ===")
        batches = []
        if args.m2_result:
            from medevolve.extraction.models import ExtractionResult as M2Result

            result = M2Result.model_validate_json(args.m2_result.read_text(encoding="utf-8"))
            text = args.document_text.read_text(encoding="utf-8") if args.document_text else None
            batches.append((None, service.align_document_extraction(result, document_text=text)))
        for extraction, chunk_text in items:
            batches.append((extraction, service.align_chunk_extraction(extraction, chunk_text=chunk_text)))
        for _, batch in batches:
            print(f"[{batch.extraction_run_id}] new={len(batch.new_records)} replayed={len(batch.replayed_run_ids)} "
                  f"failed={len(batch.failures)} event={'yes' if batch.event else 'no'}")
            for r in batch.results:
                _print_result(r)
            for f in batch.failures:
                print(f"  FAILED {f.mention_id}: {f.code} retryable={f.retryable}")
        print()

    results = [r for _, b in batches for r in b.results]
    print("mapping types:", dict(Counter(r.mapping_type.value for r in results)))
    print("review required:", sum(r.requires_review for r in results), "/", len(results))
    print("alignment.completed events in outbox:", sum(e["event_type"] == "alignment.completed" for e in outbox.events))

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("w", encoding="utf-8") as fh:
            for record in repository.all():
                fh.write(record.model_dump_json() + "\n")
        print(f"wrote {len(repository)} alignment runs to {args.out}")

    if args.enrich:
        from medevolve.enrichment import EnrichmentService

        ledger = InMemoryProposalLedger()
        enrichment = EnrichmentService(kg, ledger, InMemoryOutbox())
        print("\n=== Module 4 on these alignments ===")
        for extraction, batch in batches:
            if extraction is None:
                print("  (skipped: Module 4 consumes the shared ExtractionResult 1.0, not Module 2's 2.0)")
                continue
            proposals = enrichment.propose(extraction, batch.results)
            for p in proposals.new_proposals:
                target = f"{p.target_ref.kind.value}:{p.target_ref.id}" if p.target_ref else "-"
                print(f"  {p.action.value:<19} {p.subject_ref.id:<10} -> {target:<44} flags={','.join(p.review_flags) or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
