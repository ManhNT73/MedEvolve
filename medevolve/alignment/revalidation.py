"""MeSH snapshot update -> which stored alignments need another look (§9.4, §14.5, E2E-06).

A new snapshot never rewrites stored alignments and never moves a mapping to the "nearest"
concept. It only reports affected runs; re-aligning them with an `AlignmentService` built on the
new snapshot produces NEW runs (the MeSH digest is part of the alignment key), while the old runs
stay available for temporal benchmarks on the old snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass

from medevolve.alignment.records import AlignmentRunRecord
from medevolve.mesh.snapshot import MeshSnapshot, diff_snapshots

# Change kinds that invalidate a selected target vs. ones that only call for a re-check.
_SELECTED_INVALID = ("removed", "deactivated")
_RECHECK = ("terms_changed", "tree_changed")


@dataclass(frozen=True)
class AffectedAlignment:
    alignment_run_id: str
    mention_id: str
    reasons: tuple[str, ...]
    # True when the selected target no longer exists / is inactive in the new snapshot.
    selected_target_invalid: bool


def affected_alignments(
    records: list[AlignmentRunRecord], old: MeshSnapshot, new: MeshSnapshot
) -> list[AffectedAlignment]:
    if records and any(r.result.mesh_snapshot_id != old.snapshot_id for r in records):
        raise ValueError(f"records must all be aligned against {old.snapshot_id}")
    diff = diff_snapshots(old, new)
    by_kind = {kind: set(uris) for kind, uris in diff.items()}
    added_terms = {
        (t.label.casefold(), t.lang)
        for uri in diff["added"] + diff["terms_changed"]
        if (rec := new.get(uri)) is not None
        for c in rec.concepts
        for t in c.terms
    }
    out = []
    for record in records:
        result = record.result
        reasons: list[str] = []
        selected = result.selected_target_uri
        invalid = False
        if selected:
            for kind in _SELECTED_INVALID:
                if selected in by_kind[kind]:
                    reasons.append(f"SELECTED_TARGET_{kind.upper()}")
                    invalid = True
            for kind in _RECHECK:
                if selected in by_kind[kind]:
                    reasons.append(f"SELECTED_TARGET_{kind.upper()}")
        for cand in result.candidates:
            if cand.target_uri != selected and any(cand.target_uri in by_kind[k] for k in _SELECTED_INVALID):
                reasons.append("CANDIDATE_REMOVED_OR_DEACTIVATED")
                break
        # A NIL/ambiguous mention may now match a new or changed record exactly.
        if result.mapping_type.value in ("NIL", "AMBIGUOUS") and (record.request.surface.casefold(), record.request.language) in added_terms:
            reasons.append("NEW_TERM_MATCHES_SURFACE")
        if reasons:
            out.append(AffectedAlignment(result.alignment_run_id, result.mention_id, tuple(dict.fromkeys(reasons)), invalid))
    return out
