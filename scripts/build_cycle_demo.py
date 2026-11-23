"""Build tests/fixtures/cycles/stream_demo.json: a chronological record stream for the cycle runner.

Fixture text, not verified medical statements; `mesh:PLACEHOLDER_*` are placeholders, not MeSH IDs.

Cycle 1  dv_vi_001, dv_zh_001  (the enrichment demo batch)
Cycle 2  dv_vi_mirror          exact copy of dv_vi_001 from another site -> duplicate, not extracted
         dv_vi_002             new vi article: 'sốt cao' again (NARROWER Fever) + its description
Cycle 3  dv_vi_001_r2          revision of doc_vi_001 -> supersedes dv_vi_001 (temporal revalidation)

Usage: python scripts/build_cycle_demo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from builders import ExtractionBuilder, alignment  # noqa: E402

MESH = "mesh-2026-snapshot-A"
DENGUE, FEVER = "mesh:PLACEHOLDER_DENGUE", "mesh:PLACEHOLDER_FEVER"


def main() -> None:
    batch = json.loads((ROOT / "tests/fixtures/enrichment/batch_demo.json").read_text(encoding="utf-8"))
    upstream = json.loads((ROOT / "tests/fixtures/validation/upstream_demo.json").read_text(encoding="utf-8"))
    texts = {d["document_version_id"]: d["text"] for d in upstream["document_texts"]}
    versions = {v["document_version_id"]: v for v in upstream["document_versions"]}

    records = [
        {**{k: versions["dv_vi_001"][k] for k in ("document_id", "source_id", "language")},
         "record_id": "dv_vi_001", "acquired_at": "2026-01-05T08:00:00Z", "text": texts["dv_vi_001"]},
        {**{k: versions["dv_zh_001"][k] for k in ("document_id", "source_id", "language")},
         "record_id": "dv_zh_001", "acquired_at": "2026-01-05T09:00:00Z", "text": texts["dv_zh_001"]},
        # Same content republished elsewhere: never extracted, logged in the duplicate index.
        {"record_id": "dv_vi_mirror", "document_id": "doc_vi_mirror", "source_id": "src_demo_mirror",
         "language": "vi", "acquired_at": "2026-01-12T07:00:00Z", "text": texts["dv_vi_001"]},
    ]
    extractions = [item["extraction"] for item in batch["items"]]
    alignments = {item["extraction"]["extraction_run_id"]: item["alignments"] for item in batch["items"]}

    # Cycle 2: an independent vi article about 'sốt cao' (supports the pending provisional concept).
    e2 = ExtractionBuilder(run_id="ext_vi_002", language="vi", doc_version="dv_vi_002", chunk="chunk_vi_002",
                           source_id="src_demo_vi2")
    e2.mention("m_201", "sốt cao", "SYMPTOM_OR_SIGN",
               context="Bài viết minh họa thứ hai nhắc tới sốt cao ở người bệnh.")
    e2.description("desc_201", "m_201", "Sốt cao là mô tả minh họa trong fixture, không phải thông tin y khoa.")
    e2.mention("m_202", "Sốt xuất huyết Dengue", context="Bài viết này cũng nhắc Sốt xuất huyết Dengue.")
    ext2 = e2.build()
    records.append({"record_id": "dv_vi_002", "document_id": "doc_vi_002", "source_id": "src_demo_vi2",
                    "language": "vi", "acquired_at": "2026-01-12T08:00:00Z", "text": e2.document_text()})
    extractions.append(ext2.model_dump(mode="json"))
    alignments["ext_vi_002"] = [
        alignment("m_201", "NARROWER", FEVER, mesh_snapshot_id=MESH, run_id="align_vi_002_m_201").model_dump(mode="json"),
        alignment("m_202", "EXACT", DENGUE, mesh_snapshot_id=MESH, run_id="align_vi_002_m_202").model_dump(mode="json"),
    ]

    # Cycle 3: the source revises doc_vi_001 (new version of the same document).
    e3 = ExtractionBuilder(run_id="ext_vi_001_r2", language="vi", doc_version="dv_vi_001_r2",
                           chunk="chunk_vi_001_r2", source_id="src_demo_vi")
    e3.mention("m_301", "Sốt xuất huyết Dengue", context="Bản cập nhật: Sốt xuất huyết Dengue được mô tả lại.")
    e3.description("desc_301", "m_301", "Mô tả cập nhật minh họa cho fixture, không phải thông tin y khoa.")
    ext3 = e3.build()
    records.append({"record_id": "dv_vi_001_r2", "document_id": "doc_vi_001", "source_id": "src_demo_vi",
                    "language": "vi", "acquired_at": "2026-01-19T08:00:00Z", "text": e3.document_text()})
    extractions.append(ext3.model_dump(mode="json"))
    alignments["ext_vi_001_r2"] = [
        alignment("m_301", "EXACT", DENGUE, mesh_snapshot_id=MESH, run_id="align_vi_001_r2_m_301").model_dump(mode="json"),
    ]

    sources = upstream["sources"] + [
        {"source_id": "src_demo_mirror", "trust_tier": "TIER_DEMO_TRUSTED", "approved": True, "enabled": True,
         "allow_store": True, "license_policy": "FIXTURE_DATA_FOR_TESTS", "source_cluster_id": "cluster_demo_mirror"},
        {"source_id": "src_demo_vi2", "trust_tier": "TIER_DEMO_TRUSTED", "approved": True, "enabled": True,
         "allow_store": True, "license_policy": "FIXTURE_DATA_FOR_TESTS", "source_cluster_id": "cluster_demo_vi2"},
    ]
    # Plumbing check only (author-labelled, synthetic): MeSH id or NIL per annotated mention.
    gold = [
        {"document_version_id": "dv_vi_001", "mention_id": "m_001", "language": "vi", "gold": DENGUE},
        {"document_version_id": "dv_vi_001", "mention_id": "m_002", "language": "vi", "gold": DENGUE},
        {"document_version_id": "dv_vi_001", "mention_id": "m_003", "language": "vi", "gold": "NIL"},
        {"document_version_id": "dv_vi_001", "mention_id": "m_004", "language": "vi", "gold": "NIL"},
        {"document_version_id": "dv_zh_001", "mention_id": "m_101", "language": "zh", "gold": DENGUE},
        {"document_version_id": "dv_zh_001", "mention_id": "m_102", "language": "zh", "gold": FEVER},
        {"document_version_id": "dv_vi_002", "mention_id": "m_201", "language": "vi", "gold": "NIL"},
        {"document_version_id": "dv_vi_002", "mention_id": "m_202", "language": "vi", "gold": DENGUE},
        {"document_version_id": "dv_vi_001_r2", "mention_id": "m_301", "language": "vi", "gold": DENGUE},
    ]
    out = {
        "_note": "Cycle-runner demo stream built by scripts/build_cycle_demo.py. Fixture text, not verified "
                 "medical statements; mesh:PLACEHOLDER_* are placeholders. Gold labels are synthetic.",
        "mesh_snapshot_id": MESH,
        "sources": sources,
        "records": records,
        "cycles": [["dv_vi_001", "dv_zh_001"], ["dv_vi_mirror", "dv_vi_002"], ["dv_vi_001_r2"]],
        "extractions": extractions,
        "alignments": alignments,
        "gold_alignment": gold,
    }
    path = ROOT / "tests/fixtures/cycles/stream_demo.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
