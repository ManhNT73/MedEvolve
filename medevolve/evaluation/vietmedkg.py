"""VietMedKG (HySonLab/VietMedKG, `data/data_translated.csv`) -> local layer of a KG fixture (G_0).

One CSV row = one disease with list/text columns. Mapping (docs/vietmedkg-import.md):
  tên_bệnh                        -> LocalConcept DISEASE_OR_SYNDROME
  mô_tả_bệnh                      -> Description DEFINITION
  nguyên_nhân / cách_phòng_tránh  -> Description ETIOLOGY / PREVENTION
  triệu_chứng                     -> SYMPTOM_OR_SIGN concepts + claim disease HAS_SYMPTOM symptom
  bệnh_đi_kèm                     -> DISEASE_OR_SYNDROME concepts + claim disease ASSOCIATION disease
  phương_pháp                     -> INTERVENTION concepts + claim intervention TREATMENT_CONTEXT disease
  đề_xuất_thuốc / thuốc_phổ_biến  -> DRUG_OR_CHEMICAL concepts + claim drug TREATMENT_CONTEXT disease
  kiểm_tra                        -> TEST_OR_MEASUREMENT concepts (no claim: no predicate of the
                                     relation registry takes a test)
Other columns (category, department, cure rate, population text, foods, dishes, product listings)
are not medical concepts/relations of the pipeline's vocabulary and are skipped.

All records are `vi`, status ACCEPTED (a curated KG, not a MedEvolve proposal), no MeSH mapping
(VietMedKG has no MeSH IDs; nothing is invented). One concept per normalized label: a symptom
spelled like a disease is that disease concept. IDs are deterministic (uuid5 of the label).
Source rows are kept as evidence labels `vietmedkg:<file>:<row>` (no Evidence node).
"""

from __future__ import annotations

import ast
import csv
import hashlib
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from medevolve.domain.normalization import normalize_surface, normalize_text

NAMESPACE = uuid.UUID("6b0f3a3e-4f7e-5c1a-9d8e-7a1e2c0b5d11")
NO_INFO = {"không có thông tin", "không", "không có", "none", "nan", ""}

# Type priority when the same label appears under several columns.
TYPE_PRIORITY = ["DISEASE_OR_SYNDROME", "SYMPTOM_OR_SIGN", "INTERVENTION", "DRUG_OR_CHEMICAL", "TEST_OR_MEASUREMENT"]
LIST_COLUMNS = {  # column -> (entity type, predicate or None, disease is subject?)
    "triệu_chứng": ("SYMPTOM_OR_SIGN", "HAS_SYMPTOM", True),
    "bệnh_đi_kèm": ("DISEASE_OR_SYNDROME", "ASSOCIATION", True),
    "phương_pháp": ("INTERVENTION", "TREATMENT_CONTEXT", False),
    "đề_xuất_thuốc": ("DRUG_OR_CHEMICAL", "TREATMENT_CONTEXT", False),
    "thuốc_phổ_biến": ("DRUG_OR_CHEMICAL", "TREATMENT_CONTEXT", False),
    "kiểm_tra": ("TEST_OR_MEASUREMENT", None, True),
}
_INNER_SEP = re.compile(r"""\s*['"]\s*(?:và|,)\s*['"]\s*|\.\.\.\s*['"]\s*""")
TEXT_COLUMNS = {"mô_tả_bệnh": "DEFINITION", "nguyên_nhân": "ETIOLOGY", "cách_phòng_tránh": "PREVENTION"}


def concept_id(label: str) -> str:
    return f"MEDE:LC:{uuid.uuid5(NAMESPACE, 'vietmedkg|' + normalize_surface(label))}"


def _short(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _clean(item: str) -> str:
    item = normalize_text(item).strip(" \t'\"[](),.;:-")
    return normalize_text(item)


def parse_list(value: str) -> list[str]:
    """Tolerant parser for the CSV's list cells: "['a','b']", '["a", "b"]', "[a, b]", "a"."""
    text = (value or "").strip()
    if normalize_surface(text) in NO_INFO:
        return []
    items: Iterable[Any]
    try:
        parsed = ast.literal_eval(text)
        items = parsed if isinstance(parsed, (list, tuple)) else [parsed]
    except (ValueError, SyntaxError):
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        items = re.split(r"'\s*,\s*'|\"\s*,\s*\"|,", text) if text.count(",") else [text]
    out: list[str] = []
    seen: set[str] = set()
    # Inner separators left by the translation: "a'và'b", 'a" và "b', "a','b", "a...'b".
    pieces = [p for item in items if isinstance(item, str) for p in _INNER_SEP.split(item)]
    for item in pieces:
        clean = _clean(item)
        key = normalize_surface(clean)
        if len(clean) < 2 or key in NO_INFO or key in seen:
            continue
        seen.add(key)
        out.append(clean)
    return out


def read_rows(path: Path) -> list[dict[str, str]]:
    csv.field_size_limit(10**9)
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def build_local_layer(rows: list[dict[str, str]], *, source_name: str, mesh_snapshot_id: str,
                      note: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (fixture without `mesh_records`, import stats)."""
    concepts: dict[str, dict[str, Any]] = {}  # normalized label -> concept
    descriptions: dict[str, dict[str, Any]] = {}
    claims: dict[str, dict[str, Any]] = {}
    stats: Counter = Counter()

    def concept(label: str, entity_type: str, row_ev: str) -> str:
        key = normalize_surface(label)
        c = concepts.get(key)
        if c is None:
            c = concepts[key] = {"local_concept_id": concept_id(label), "preferred_label": label, "language": "vi",
                                 "status": "ACCEPTED", "entity_type": entity_type, "_evidence": {row_ev}}
            stats[f"concepts.{entity_type}"] += 1
        else:
            c["_evidence"].add(row_ev)
            if TYPE_PRIORITY.index(entity_type) < TYPE_PRIORITY.index(c["entity_type"]):
                stats[f"concepts.{c['entity_type']}"] -= 1
                stats[f"concepts.{entity_type}"] += 1
                c["entity_type"] = entity_type
        return c["local_concept_id"]

    for i, row in enumerate(rows, start=2):  # row 1 = header
        ev = f"vietmedkg:{source_name}:row{i}"
        name = _clean(row.get("tên_bệnh", ""))
        if len(name) < 2 or normalize_surface(name) in NO_INFO:
            stats["rows_skipped_no_name"] += 1
            continue
        disease = concept(name, "DISEASE_OR_SYNDROME", ev)
        for column, dtype in TEXT_COLUMNS.items():
            text = normalize_text(row.get(column, ""))
            if normalize_surface(text) in NO_INFO or len(text) < 10:
                continue
            did = f"vmkg_d_{_short(disease, dtype, text)}"
            if did in descriptions:
                descriptions[did]["evidence_ids"].append(ev)
                stats["descriptions_duplicate"] += 1
                continue
            descriptions[did] = {"description_id": did, "target": disease, "text": text, "lang": "vi",
                                 "description_type": dtype, "evidence_ids": [ev]}
            stats[f"descriptions.{dtype}"] += 1
        for column, (etype, predicate, disease_is_subject) in LIST_COLUMNS.items():
            for item in parse_list(row.get(column, "")):
                other = concept(item, etype, ev)
                if predicate is None:
                    continue
                if other == disease:
                    stats["claims_self_loop_skipped"] += 1
                    continue
                subject, obj = (disease, other) if disease_is_subject else (other, disease)
                cid = f"vmkg_c_{_short(subject, predicate, obj)}"
                if cid in claims:
                    if ev not in claims[cid]["evidence_ids"]:
                        claims[cid]["evidence_ids"].append(ev)
                    stats["claims_duplicate"] += 1
                    continue
                claims[cid] = {"claim_id": cid, "subject": subject, "predicate": predicate, "object": obj,
                               "polarity": "POSITIVE", "modality": "ASSERTED", "qualifiers": {},
                               "evidence_ids": [ev], "lang": "vi"}
                stats[f"claims.{predicate}"] += 1
    local_concepts = []
    for c in concepts.values():
        ev = sorted(c.pop("_evidence"))
        local_concepts.append(c)
        stats["concept_rows_max"] = max(stats["concept_rows_max"], len(ev))
    fixture = {
        "_note": note, "revision": 1, "mesh_snapshot_id": mesh_snapshot_id,
        "local_concepts": sorted(local_concepts, key=lambda c: c["local_concept_id"]),
        "lexical_terms": [],
        "descriptions": sorted(descriptions.values(), key=lambda d: d["description_id"]),
        "claims": sorted(claims.values(), key=lambda c: c["claim_id"]),
    }
    stats["rows"] = len(rows)
    stats["local_concepts"] = len(local_concepts)
    stats["descriptions"] = len(descriptions)
    stats["claims"] = len(claims)
    return fixture, {k: v for k, v in sorted(stats.items()) if v}
