"""Module 4 on the demo batch (vi + zh) that stands in for modules 1–3 output."""

import json
from collections import Counter
from pathlib import Path

from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment import EnrichmentService, load_policy_config
from medevolve.persistence.memory import InMemoryKGSnapshot, InMemoryOutbox, InMemoryProposalLedger

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "enrichment"


def _run(repeat: int):
    kg = InMemoryKGSnapshot.from_json_file(FIXTURES / "kg_snapshot.json")
    ledger, outbox = InMemoryProposalLedger(), InMemoryOutbox()
    service = EnrichmentService(kg, ledger, outbox, config=load_policy_config(ROOT / "configs" / "enrichment_policy.yaml"))
    items = json.loads((FIXTURES / "batch_demo.json").read_text(encoding="utf-8"))["items"]
    for _ in range(repeat):
        for item in items:
            service.propose(
                ExtractionResult.model_validate(item["extraction"]),
                [AlignmentResult.model_validate(a) for a in item["alignments"]],
            )
    return ledger, outbox


def test_demo_batch_produces_expected_actions_and_is_idempotent():
    ledger, outbox = _run(repeat=3)
    assert Counter(p.action.value for p in ledger.all()) == {
        "ENRICH_LEXICAL": 3,       # Sốt xuất huyết Dengue, 登革热, 发热
        "ATTACH_EVIDENCE": 1,      # 'sốt xuất huyết' already denotes Dengue
        "CREATE_PROVISIONAL": 1,   # 'sốt cao' NARROWER than Fever
        "HUMAN_REVIEW": 1,         # 'sốt siêu vi' AMBIGUOUS
        "ENRICH_DESCRIPTION": 2,   # vi + zh descriptions on the Dengue record
        "ENRICH_CLAIM": 2,         # zh claim; vi claim references the provisional 'sốt cao' (depends_on)
        "LINK_RELATION": 1,        # 'sốt cao' NARROWER Fever: typed relation, never identity (paper §2)
    }
    assert len(outbox.events) == len(ledger) == 11
    assert all(p.mesh_snapshot_id == "mesh-2026-snapshot-A" for p in ledger.all())
