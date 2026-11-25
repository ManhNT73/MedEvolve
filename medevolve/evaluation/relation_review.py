"""Blinded expert assessment of accepted relations (paper §2: P_supp and R_conf).

Protocol:
1. `accepted_relations` lists the active MedicalClaims a configuration added, each with the cited
   document versions and the exact quoted spans (offsets are code points of the normalized text).
2. `build_review_sample` draws up to `n` relations per configuration (deterministic seed; all of
   them when fewer), gives each an opaque item id and shuffles all configurations together. The
   reviewer file has no configuration; the key file maps item -> configuration (kept by the organiser).
3. Two reviewers label each item independently: `supported` (the cited document versions support the
   relation as stated, with its qualifiers) and `unresolved_conflict` (a contextual or temporal
   conflict remains unresolved). Disagreements are settled in a joint review -> adjudicated labels.
4. `score_reviews` gives, per configuration, P_supp = % supported and R_conf = % unresolved conflict
   on the adjudicated labels, plus Cohen's kappa of the two independent passes.
"""

from __future__ import annotations

import random
from collections import defaultdict
from typing import Any

from medevolve.domain.evolution import VISIBLE_STATUSES, NodeKey, NodeLabel
from medevolve.domain.hashing import stable_hash
from medevolve.domain.ports import UpstreamRecords
from medevolve.persistence.graph_memory import GraphState, official_cached

_VISIBLE = {s.value for s in VISIBLE_STATUSES}


def concept_label(state: GraphState, ref: dict[str, str]) -> str:
    if ref.get("kind") == "LOCAL_CONCEPT":
        props = state.node(NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=ref["id"])) or {}
        return str(props.get("preferred_label", ref["id"]))
    # Terms are projected in record order (preferred concept first, its preferred term first), so the
    # first HAS_TERM edge is the preferred label; alphabetical order would pick any entry term.
    return official_cached(state, "first_term_label", lambda: _first_term_labels(state)).get(ref["id"], ref["id"])


def _first_term_labels(state: GraphState) -> dict[str, str]:
    """MeSH record id -> label of its first HAS_TERM edge (one pass over the official layer)."""
    out: dict[str, str] = {}
    for (etype, src, tgt), _ in state.edges.official.items():
        if etype == "HAS_TERM" and src[0] == NodeLabel.MESH_RECORD.value and src[1] not in out:
            out[src[1]] = (state.nodes.get(tgt) or {}).get("label", "")
    return out


def accepted_relations(state: GraphState, upstream: UpstreamRecords) -> list[dict[str, Any]]:
    out = []
    for (label, nid), props in sorted(state.nodes.items()):
        if label != NodeLabel.MEDICAL_CLAIM.value or props.get("seeded"):
            continue
        if props.get("record_status", "ACTIVE") not in _VISIBLE:
            continue
        evidence = []
        for eid in props.get("evidence_ids", []):
            ev = state.node(NodeKey(label=NodeLabel.EVIDENCE, id=eid)) or {}
            text = upstream.get_document_text(ev.get("document_version_id", ""))
            b, e = ev.get("start_char"), ev.get("end_char")
            quote = text.text[b:e] if text is not None and isinstance(b, int) and isinstance(e, int) else None
            evidence.append({"evidence_id": eid, "document_version_id": ev.get("document_version_id"),
                             "start_char": b, "end_char": e, "quote": quote})
        out.append({
            "claim_id": nid,
            "subject": concept_label(state, props["subject_ref"]),
            "predicate": props["predicate"],
            "object": concept_label(state, props["object_ref"]),
            "polarity": props.get("polarity"),
            "modality": props.get("modality"),
            "statement_kind": props.get("statement_kind"),
            "qualifiers": props.get("qualifiers", []),
            "evidence": evidence,
        })
    return out


def build_review_sample(
    relations_by_config: dict[str, list[dict[str, Any]]], *, n: int = 500, seed: str = "medevolve-review-v1"
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(blinded items for reviewers, key item_id -> configuration)."""
    items, key = [], {}
    for config in sorted(relations_by_config):
        relations = sorted(relations_by_config[config], key=lambda r: r["claim_id"])
        rng = random.Random(stable_hash([seed, config]))
        chosen = relations if len(relations) <= n else rng.sample(relations, n)
        for rel in chosen:
            item_id = "R-" + stable_hash([seed, config, rel["claim_id"]])[:12]
            key[item_id] = config
            items.append({"item_id": item_id, **{k: v for k, v in rel.items() if k != "claim_id"}})
    random.Random(stable_hash([seed, "shuffle"])).shuffle(items)
    return items, key


def cohen_kappa(a: list[bool], b: list[bool]) -> float | None:
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    expected = pa * pb + (1 - pa) * (1 - pb)
    return round((observed - expected) / (1 - expected), 4) if expected < 1 else 1.0


def score_reviews(
    key: dict[str, str],
    adjudicated: list[dict[str, Any]],
    *,
    reviewer_a: list[dict[str, Any]] | None = None,
    reviewer_b: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per configuration: n, P_supp (%), R_conf (%), and inter-reviewer kappa before adjudication."""
    by_config: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in adjudicated:
        by_config[key[row["item_id"]]].append(row)
    out: dict[str, dict[str, Any]] = {}
    for config, rows in sorted(by_config.items()):
        n = len(rows)
        out[config] = {
            "n": n,
            "P_supp": round(100 * sum(bool(r["supported"]) for r in rows) / n, 2),
            "R_conf": round(100 * sum(bool(r["unresolved_conflict"]) for r in rows) / n, 2),
        }
        if reviewer_a is not None and reviewer_b is not None:
            ids = {r["item_id"] for r in rows}
            a = {r["item_id"]: r for r in reviewer_a if r["item_id"] in ids}
            b = {r["item_id"]: r for r in reviewer_b if r["item_id"] in ids}
            both = sorted(set(a) & set(b))
            for label in ("supported", "unresolved_conflict"):
                out[config][f"kappa_{label}"] = cohen_kappa([bool(a[i][label]) for i in both],
                                                            [bool(b[i][label]) for i in both])
    return out
