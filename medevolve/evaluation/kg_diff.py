"""KG before/after a run: what changed in the local layer, and which accepted action changed it.

Two views, written by scripts/run_live.py and read by scripts/diff_kg.py:
- `change_log(graph, upstream)`: one entry per graph commit (ground truth of every write): the proposal,
  its action / paper change type, graph version (t, j), source documents, evidence quotes, the primitive
  ops, and which *seed* records (G_0, e.g. imported VietMedKG) it touched.
- `diff_local_layers(before, after)`: fixture-level diff by record id (local layer only), each added or
  changed record tagged `on_seed` when it attaches to a concept of G_0's local layer.
`render_markdown` turns both (plus Module 3's alignments) into a readable report.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from medevolve.domain.enums import RefKind, UpdateAction, change_type_of
from medevolve.domain.evolution import NodeKey, NodeLabel
from medevolve.domain.ports import UpstreamRecords
from medevolve.evaluation.relation_review import concept_label
from medevolve.persistence.graph_memory import GraphState, InMemoryGraphStore

_SHOWN_PROPS = ("preferred_label", "surface", "text", "predicate", "relation", "mapping_type", "mapping_status",
                "status", "record_status", "entity_type", "language", "merged_into", "term_type", "description_type")
_REF_PROPS = ("subject_ref", "object_ref", "target_ref")
_KIND_OF_LABEL = {NodeLabel.MEDICAL_CLAIM.value: RefKind.MEDICAL_CLAIM, NodeLabel.DESCRIPTION.value: RefKind.DESCRIPTION,
                  NodeLabel.LEXICAL_TERM.value: RefKind.LEXICAL_TERM}


def _short(value: Any, limit: int = 240) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def _ref_label(state: GraphState, ref: dict[str, str] | None) -> str | None:
    if not ref:
        return None
    if ref.get("kind") in ("LOCAL_CONCEPT", "MESH_RECORD"):
        return concept_label(state, ref)
    return ref.get("id")


def _node_label(state: GraphState, key: NodeKey) -> str:
    props = state.node(key) or {}
    if key.label is NodeLabel.LOCAL_CONCEPT:
        return str(props.get("preferred_label", key.id))
    if key.label is NodeLabel.MESH_RECORD:
        return concept_label(state, {"kind": "MESH_RECORD", "id": key.id})
    return str(props.get("surface") or props.get("predicate") or _short(props.get("text"), 60) or key.id)


def _is_seed(state: GraphState, key: NodeKey) -> bool:
    return bool((state.node(key) or {}).get("seeded"))


def change_log(graph: InMemoryGraphStore, upstream: UpstreamRecords) -> list[dict[str, Any]]:
    state = graph.state
    out = []
    texts: dict[str, Any] = {}

    def quote(evidence_id: str) -> dict[str, Any]:
        ev = state.node(NodeKey(label=NodeLabel.EVIDENCE, id=evidence_id)) or {}
        dv = ev.get("document_version_id")
        if dv and dv not in texts:
            texts[dv] = upstream.get_document_text(dv)
        text = texts.get(dv)
        b, e = ev.get("start_char"), ev.get("end_char")
        q = text.text[b:e] if text is not None and isinstance(b, int) and isinstance(e, int) else None
        return {"evidence_id": evidence_id, "document_version_id": dv, "quote": _short(q, 400)}

    for c in graph.commits():
        meta = c.metadata or {}
        action = meta.get("action")
        ops, seed_touched, seed_candidates = [], {}, {}
        main_kind = None
        for op in c.ops:
            if op.node is not None:
                if op.node.label in (NodeLabel.EVIDENCE, NodeLabel.DOCUMENT_VERSION, NodeLabel.SOURCE):
                    continue
                props = {k: _short(op.props[k]) for k in _SHOWN_PROPS if k in op.props}
                for k in _REF_PROPS:
                    if op.props.get(k):
                        props[k.removesuffix("_ref")] = {"id": op.props[k]["id"], "label": _ref_label(state, op.props[k])}
                if op.created and op.node.label.value in _KIND_OF_LABEL:
                    main_kind = main_kind or _KIND_OF_LABEL[op.node.label.value]
                entry = {"op": op.op, "node": op.node.label.value, "id": op.node.id, "created": op.created,
                         "props": props}
                if op.before:
                    entry["before"] = {k: _short(v) for k, v in op.before.items() if k in _SHOWN_PROPS}
                if _is_seed(state, op.node):
                    seed_touched[op.node.id] = _node_label(state, op.node)
                for k in _REF_PROPS:
                    ref = op.props.get(k)
                    if ref and ref.get("kind") == "LOCAL_CONCEPT":
                        rkey = NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=ref["id"])
                        if _is_seed(state, rkey):
                            seed_touched[ref["id"]] = _node_label(state, rkey)
                ops.append(entry)
            elif op.edge is not None:
                src, tgt = op.edge.source, op.edge.target
                if NodeLabel.EVIDENCE in (src.label, tgt.label) or op.edge.type.value in ("PART_OF", "PUBLISHED_BY"):
                    continue
                props = {k: _short(op.props[k]) for k in _SHOWN_PROPS if k in op.props}
                ops.append({"op": op.op, "edge": op.edge.type.value, "created": op.created,
                            "source": {"node": src.label.value, "id": src.id, "label": _node_label(state, src)},
                            "target": {"node": tgt.label.value, "id": tgt.id, "label": _node_label(state, tgt)},
                            "props": props})
                for key in (src, tgt):
                    if key.label is NodeLabel.LOCAL_CONCEPT and _is_seed(state, key):
                        if op.edge.type.value == "CANDIDATE_MATCH":  # non-asserting: retrieval candidate only
                            seed_candidates[key.id] = _node_label(state, key)
                        else:
                            seed_touched[key.id] = _node_label(state, key)
        change_type = None
        if action:
            ct = change_type_of(UpdateAction(action), main_kind)
            change_type = ct.value if ct else None
        out.append({
            "update_event_id": c.update_event_id, "kind": c.kind.value, "proposal_id": c.proposal_id,
            "action": action, "change_type": change_type,
            "graph_version": [meta.get("cycle_index"), meta.get("cycle_step")],
            "revision": [c.revision_before, c.revision_after],
            "target": meta.get("target_ref_after") and {
                "id": meta["target_ref_after"]["id"], "label": _ref_label(state, meta["target_ref_after"])},
            "document_version_ids": meta.get("document_version_ids", []),
            "validated_by": meta.get("validated_by"),
            "evidence": [quote(e) for e in meta.get("evidence_ids", [])],
            "seed_touched": [{"id": k, "label": v} for k, v in sorted(seed_touched.items())],
            "seed_candidates": [{"id": k, "label": v} for k, v in sorted(seed_candidates.items())
                                if k not in seed_touched],
            "ops": ops,
        })
    return out


def split_candidate_seeds(change: dict[str, Any]) -> dict[str, Any]:
    """Re-derive `seed_touched` from a stored change (kg_changes.json written before `seed_candidates`
    existed): a seed reached only through CANDIDATE_MATCH edges is a retrieval candidate, not a change on it."""
    if "seed_candidates" in change:
        return change
    asserted: set[str] = set()
    for op in change["ops"]:
        if "edge" in op:
            if op["edge"] != "CANDIDATE_MATCH":
                asserted |= {op["source"]["id"], op["target"]["id"]}
        else:
            asserted.add(op["id"])
            asserted |= {v["id"] for v in op.get("props", {}).values() if isinstance(v, dict) and "id" in v}
    seeds = change["seed_touched"]
    return {**change, "seed_touched": [s for s in seeds if s["id"] in asserted],
            "seed_candidates": [s for s in seeds if s["id"] not in asserted]}


# ------------------------------------------------------------------ fixture diff


def _anchors(section: str, item: dict[str, Any]) -> list[str]:
    if section == "lexical_terms":
        return list(item.get("denotes", []))
    if section == "descriptions":
        return [item["target"]]
    if section == "claims":
        return [item["subject"], item["object"]]
    if section == "concept_relations":
        return [item["source"], item["target"]]
    if section == "redirects":
        return [item["from"], item["to"]]
    if section == "local_concepts":
        return [item["local_concept_id"]]
    return []


_ID = {
    "local_concepts": lambda x: x["local_concept_id"], "lexical_terms": lambda x: x["term_id"],
    "descriptions": lambda x: x["description_id"], "claims": lambda x: x["claim_id"],
    "concept_relations": lambda x: f"{x['source']}|{x['relation']}|{x['target']}",
    "redirects": lambda x: f"{x['from']}->{x['to']}",
}
_COMPARED = {
    "local_concepts": ("preferred_label", "status", "entity_type"),
    "lexical_terms": ("surface", "denotes", "term_type"),
    "descriptions": ("text",),
    "claims": ("predicate", "polarity", "modality", "qualifiers"),
    "concept_relations": (),
    "redirects": (),
}


def diff_local_layers(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    seed_concepts = {c["local_concept_id"] for c in before.get("local_concepts", [])}
    labels = {c["local_concept_id"]: c["preferred_label"] for c in before.get("local_concepts", [])}
    labels.update({c["local_concept_id"]: c["preferred_label"] for c in after.get("local_concepts", [])})
    sections: dict[str, Any] = {}
    for section, key_of in _ID.items():
        old = {key_of(x): x for x in before.get(section, [])}
        new = {key_of(x): x for x in after.get(section, [])}
        added, removed, changed = [], [], []
        for k in sorted(new.keys() - old.keys()):
            item = new[k]
            anchors = _anchors(section, item)
            added.append({"id": k, "on_seed": section != "local_concepts" and any(a in seed_concepts for a in anchors),
                          "to_mesh": any(a.startswith("mesh:") for a in anchors),
                          "anchors": [{"id": a, "label": labels.get(a, a)} for a in anchors], "item": item})
        for k in sorted(old.keys() - new.keys()):
            removed.append({"id": k, "item": old[k]})
        for k in sorted(old.keys() & new.keys()):
            o, n = old[k], new[k]
            fields = {f: [o.get(f), n.get(f)] for f in _COMPARED[section] if o.get(f) != n.get(f)}
            new_ev = sorted(set(n.get("evidence_ids", [])) - set(o.get("evidence_ids", [])))
            if fields or new_ev:
                anchors = _anchors(section, n)
                changed.append({"id": k, "fields": fields, "evidence_added": new_ev,
                                "on_seed": any(a in seed_concepts for a in anchors),
                                "anchors": [{"id": a, "label": labels.get(a, a)} for a in anchors]})
        sections[section] = {"before": len(old), "after": len(new), "added": added, "removed": removed,
                             "changed": changed}
    summary = {
        s: {"before": v["before"], "after": v["after"], "added": len(v["added"]),
            "added_on_seed": sum(a["on_seed"] for a in v["added"]),
            "added_to_mesh": sum(a["to_mesh"] for a in v["added"]),
            "removed": len(v["removed"]), "changed": len(v["changed"]),
            "changed_on_seed": sum(c["on_seed"] for c in v["changed"])}
        for s, v in sections.items()
    }
    return {"summary": summary, "sections": sections}


def seed_coverage(alignments: list[dict[str, Any]], seed_concepts: set[str]) -> dict[str, Any]:
    """Module 3 targets per document: seed local concept (e.g. VietMedKG) / MeSH / other local / none."""
    per_doc: dict[str, Counter] = defaultdict(Counter)
    for a in alignments:
        t = a.get("target") or ""
        bucket = ("seed" if t in seed_concepts else "mesh" if t.startswith("mesh:") or "nlm.nih.gov" in t
                  else "local_new" if t.startswith("MEDE:LC:") else "none")
        per_doc[a["document_version_id"]][bucket] += 1
        per_doc[a["document_version_id"]]["mentions"] += 1
    total = sum((c for c in per_doc.values()), Counter())
    return {"total": dict(total), "per_document": {d: dict(c) for d, c in sorted(per_doc.items())}}


# ------------------------------------------------------------------ report


def _label(anchor: dict[str, str]) -> str:
    return f"{anchor['label']}" if anchor["label"] != anchor["id"] else anchor["id"]


def render_markdown(diff: dict[str, Any], changes: list[dict[str, Any]], coverage: dict[str, Any],
                    documents: dict[str, str] | None = None, title: str = "KG before / after") -> str:
    documents = documents or {}
    lines = [f"# {title}", "", "## Local layer: G_0 → G_final", "",
             "| section | G_0 | G_final | added | on a seed concept | to MeSH | changed (seed) | removed |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for s, v in diff["summary"].items():
        lines.append(f"| {s} | {v['before']} | {v['after']} | {v['added']} | {v['added_on_seed']} | "
                     f"{v['added_to_mesh']} | {v['changed']} ({v['changed_on_seed']}) | {v['removed']} |")
    applies = [c for c in changes if c["kind"] == "APPLY"]
    by_action = Counter((c["change_type"], c["action"]) for c in applies)
    lines += ["", f"## Accepted actions ({len(applies)} commits)", "",
              "| change type | action | commits | touching seed | seed only as CANDIDATE_MATCH |", "|---|---|---:|---:|---:|"]
    for (ct, action), n in sorted(by_action.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        group = [c for c in applies if (c["change_type"], c["action"]) == (ct, action)]
        seed_n = sum(1 for c in group if c["seed_touched"])
        cand_n = sum(1 for c in group if not c["seed_touched"] and c.get("seed_candidates"))
        lines.append(f"| {ct} | {action} | {n} | {seed_n} | {cand_n} |")
    lines += ["", "## Module 3 targets per document", "",
              "| document | mentions | → seed (G_0 local) | → MeSH | → new local | none |", "|---|---:|---:|---:|---:|---:|"]
    for d, c in coverage["per_document"].items():
        lines.append(f"| {documents.get(d, d)} | {c.get('mentions', 0)} | {c.get('seed', 0)} | {c.get('mesh', 0)} | "
                     f"{c.get('local_new', 0)} | {c.get('none', 0)} |")
    t = coverage["total"]
    lines.append(f"| **all** | {t.get('mentions', 0)} | {t.get('seed', 0)} | {t.get('mesh', 0)} | "
                 f"{t.get('local_new', 0)} | {t.get('none', 0)} |")
    touched = [c for c in applies if c["seed_touched"]]
    lines += ["", f"## Changes on seed concepts ({len(touched)} commits)", ""]
    for c in touched:
        seeds = ", ".join(s["label"] for s in c["seed_touched"])
        version = f"({c['graph_version'][0]},{c['graph_version'][1]}) " if c["graph_version"][0] is not None else ""
        lines.append(f"- {version}**{c['action']}** on {seeds}")
        for ev in c["evidence"][:2]:
            if ev.get("quote"):
                lines.append(f"  - «{ev['quote']}» ({documents.get(ev['document_version_id'], ev['document_version_id'])})")
    created = diff["sections"]["local_concepts"]["added"]
    lines += ["", f"## New local concepts ({len(created)})", ""]
    links: dict[str, list[str]] = defaultdict(list)
    for section in ("lexical_terms", "claims", "concept_relations", "descriptions"):
        for a in diff["sections"][section]["added"]:
            for anchor in a["anchors"]:
                links[anchor["id"]].append(section)
    for a in created:
        item = a["item"]
        lines.append(f"- {item['preferred_label']} ({item.get('entity_type')}, {item['language']}, {item['status']})"
                     f" — {dict(Counter(links.get(a['id'], [])))}")
    for section, heading in (("claims", "New claims"), ("concept_relations", "New typed relations"),
                             ("lexical_terms", "New aliases / mappings"), ("descriptions", "New descriptions")):
        added = diff["sections"][section]["added"]
        lines += ["", f"## {heading} ({len(added)})", ""]
        for a in added:
            item, anchors = a["item"], a["anchors"]
            seed = " [seed]" if a["on_seed"] else ""
            if section == "claims":
                lines.append(f"- {_label(anchors[0])} **{item['predicate']}** {_label(anchors[1])}{seed}")
            elif section == "concept_relations":
                lines.append(f"- {_label(anchors[0])} **{item['relation']}** {_label(anchors[1])}{seed}")
            elif section == "lexical_terms":
                lines.append(f"- «{item['surface']}» ({item['lang']}) → {', '.join(_label(x) for x in anchors)}{seed}")
            else:
                lines.append(f"- {_label(anchors[0])}{seed}: {_short(item['text'], 200)}")
    changed = [(s, c) for s, v in diff["sections"].items() for c in v["changed"]]
    lines += ["", f"## Changed records ({len(changed)})", ""]
    for s, c in changed:
        what = ", ".join(f"{f}: {o!r} → {n!r}" for f, (o, n) in c["fields"].items())
        ev = f" +{len(c['evidence_added'])} evidence" if c["evidence_added"] else ""
        lines.append(f"- {s} {c['id']} ({', '.join(_label(a) for a in c['anchors'])}){' [seed]' if c['on_seed'] else ''}: "
                     f"{what}{ev}")
    return "\n".join(lines) + "\n"
