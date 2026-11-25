"""Write JSON Schemas for the module-boundary contracts into `schemas/` (spec §22).

The extraction contract (2.0) is owned and exported by Module 2:
`python -m medevolve.extraction schemas --output schemas/extraction` (result.v2.schema.json).

Usage: python scripts/export_schemas.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.domain.events import AlignmentCompleted  # noqa: E402
from medevolve.domain.evolution import (  # noqa: E402
    ApplyConflict,
    MeshSnapshotUpdated,
    UpdateApplied,
    UpdateEvent,
)
from medevolve.domain.local_layer import ConceptView, LocalConceptRecord  # noqa: E402
from medevolve.domain.proposal import UpdateProposal  # noqa: E402
from medevolve.domain.schemas import AlignmentResult  # noqa: E402
from medevolve.domain.validation import (  # noqa: E402
    ProposalAccepted,
    ProposalReviewRequested,
    ReviewTask,
    ValidationResult,
)

MODELS = {
    "alignment": AlignmentResult,
    "alignment_completed": AlignmentCompleted,
    "update_proposal": UpdateProposal,
    "validation_result": ValidationResult,
    "review_task": ReviewTask,
    "proposal_accepted": ProposalAccepted,
    "proposal_review_requested": ProposalReviewRequested,
    "update_event": UpdateEvent,
    "update_applied": UpdateApplied,
    "apply_conflict": ApplyConflict,
    "mesh_snapshot_updated": MeshSnapshotUpdated,
    # Local layer read side (local-layer-design.md): concept + local information + allowed links.
    "local_concept_record": LocalConceptRecord,
    "concept_view": ConceptView,
}


def main() -> None:
    out_dir = ROOT / "schemas"
    out_dir.mkdir(exist_ok=True)
    for name, model in MODELS.items():
        path = out_dir / f"{name}.schema.json"
        path.write_text(json.dumps(model.model_json_schema(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
