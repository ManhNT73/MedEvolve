"""Reviewers between cycles from a JSON decision file (paper §2: "Proposals approved by reviewers
re-enter later cycles"; setup: an annotator resolves the review tasks raised in the previous cycle).

One file per experiment configuration. The run is replayed from G_0 every time, so nothing but the
file has to persist between runs:

1. `run_cycles.py --review-file F` runs cycle 1. The pre-apply review tasks still open after it are
   written to F with `"decision": null` and the context a reviewer needs (action, payload, quoted
   evidence, validation codes); the run stops (awaiting review).
2. The annotator fills `decision` (APPROVE | REJECT | DEFER), `reviewer` and `reason` in F.
3. The same command replays cycle 1, applies the decisions, runs cycle 2, and stops at its tasks.
   After the last cycle no tasks are exported: what is still pending then counts as not accepted.

Decisions are keyed by `review_task_id`, which is deterministic (proposal + validation run, and the
validation run fingerprints every input it read). Two guards keep a replay honest:
- the file is bound to one experiment (stream, KG, variant, cycles, policies): a mismatch is refused;
- after each cycle the state digest (graph commits, proposal statuses, review tasks) is recorded with
  the decisions applied before it; a replay with the same earlier decisions must reproduce it, and a
  decision recorded for a task that no longer exists is an error (`REPLAY_DIVERGED`). If the reviewer
  changes an earlier decision, later cycles are recomputed and their now-unmatched decisions move to
  `orphaned` (kept, never deleted).

`DEFER` leaves the proposal pending (it blocks only its dependents) and lets the run continue; the
same task is not asked again. Only PRE_APPLY tasks are handled (post-accept audits are not part of
the experiment protocol).
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from medevolve.domain.enums import ActorRole, RefKind, ReviewDecision, ReviewTaskKind, UpdateAction
from medevolve.domain.hashing import stable_hash
from medevolve.domain.refs import Ref
from medevolve.domain.validation import ReviewTask
from medevolve.evaluation.relation_review import concept_label
from medevolve.orchestration.cycle import CycleRunner

FORMAT = "medevolve.review-decisions/1"
DECISIONS = ("APPROVE", "REJECT", "DEFER")
CONTEXT_CHARS = 80
INSTRUCTIONS = (
    "For every task with decision null: set decision to APPROVE, REJECT or DEFER, and fill reviewer "
    "(your ID) and reason, then run the same command again. Do not edit other fields. Decisions are "
    "keyed by review_task_id. DEFER leaves the proposal pending (not accepted) and is not asked again."
)


class ReviewFileError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _dump(config: Any) -> Any:
    return config.model_dump(mode="json") if config is not None and hasattr(config, "model_dump") else config


def experiment_identity(
    *,
    variant: str,
    stream_path: str | Path,
    kg_path: str | Path,
    n_cycles: int | None,
    validation_config: Any,
    enrichment_config: Any = None,
    evolution_config: Any = None,
    mesh_digest: str | None = None,
    alignment: dict[str, Any] | None = None,
    final_review_cycle: bool = False,
) -> dict[str, Any]:
    """Everything that decides which review tasks a run raises. A decision file is bound to it.

    `mesh_digest` = `MeshSnapshot.manifest.source_digest` of the release Module 3 / lexical matching
    read; `alignment` = how Module 3 runs (`{"mode": "stream"}` or live with its policy).
    """
    identity = {
        "variant": variant,
        "stream_sha256": file_sha256(stream_path),
        "kg_sha256": file_sha256(kg_path),
        "mesh_digest": mesh_digest,
        "n_cycles": n_cycles,
        "alignment": alignment or {"mode": "stream"},
        "validation_config": _dump(validation_config),
        "enrichment_config": _dump(enrichment_config),
        "evolution_config": _dump(evolution_config),
    }
    if final_review_cycle:  # only when set, so files written before the option keep their identity
        identity["final_review_cycle"] = True
    return identity


def cycle_digest(runner: CycleRunner) -> str:
    """State after a cycle: Module 3 verdicts, graph commits, proposal statuses, review tasks (no timestamps)."""
    commits = [[c.update_event_id, c.kind.value, c.revision_after, c.proposal_id, sorted(c.footprint)]
               for c in runner.graph.commits()]
    proposals = sorted([p.proposal_id, p.status.value] for p in runner.ledger.all())
    tasks = sorted([t.review_task_id, t.status.value, t.decision.value if t.decision else ""]
                   for t in runner.reviews.all())
    alignments = sorted([rid, mid, a.alignment_run_id, a.mapping_type.value, a.selected_target_uri or "",
                         a.alignment_status.value, sorted(a.reason_codes)]
                        for (rid, mid), a in runner.alignment_log.items())
    return stable_hash({"revision": runner.graph.revision, "commits": commits, "proposals": proposals, "tasks": tasks,
                        "alignments": alignments})


# ------------------------------------------------------------------ the file


class ReviewFile:
    def __init__(self, path: Path, data: dict[str, Any]):
        self.path, self.data = path, data

    @classmethod
    def open(cls, path: str | Path, experiment: dict[str, Any]) -> ReviewFile:
        path = Path(path)
        fingerprint = stable_hash(experiment)
        if not path.exists():
            return cls(path, {"format": FORMAT, "instructions": INSTRUCTIONS,
                              "experiment": {"fingerprint": fingerprint, **experiment},
                              "replay": [], "tasks": [], "orphaned": []})
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ReviewFileError("REVIEW_FILE_INVALID", f"{path} is not valid JSON ({exc})") from exc
        if data.get("format") != FORMAT:
            raise ReviewFileError("REVIEW_FILE_INVALID", f"{path}: format must be {FORMAT!r}")
        recorded = data.get("experiment", {})
        if recorded.get("fingerprint") != fingerprint:
            changed = sorted(k for k in experiment if recorded.get(k) != experiment[k])
            raise ReviewFileError(
                "EXPERIMENT_MISMATCH",
                f"{path} was recorded for another experiment (differs in: {', '.join(changed) or 'fingerprint'}). "
                "Use one decision file per configuration; changing data or policy needs a new file.")
        data.setdefault("replay", [])
        data.setdefault("tasks", [])
        data.setdefault("orphaned", [])
        review_file = cls(path, data)
        review_file._check_entries()
        return review_file

    def _check_entries(self) -> None:
        seen: set[str] = set()
        for entry in self.data["tasks"]:
            task_id = entry.get("review_task_id")
            where = f"task {task_id or '?'}"
            if not isinstance(task_id, str) or not task_id:
                raise ReviewFileError("REVIEW_FILE_INVALID", "every task needs a review_task_id")
            if task_id in seen:
                raise ReviewFileError("REVIEW_FILE_INVALID", f"{where} appears twice")
            seen.add(task_id)
            if not isinstance(entry.get("cycle"), int) or entry["cycle"] < 1:
                raise ReviewFileError("REVIEW_FILE_INVALID", f"{where}: cycle must be an integer >= 1")
            decision = entry.get("decision")
            if decision is None:
                continue
            if decision not in DECISIONS:
                raise ReviewFileError("REVIEW_FILE_INVALID", f"{where}: decision must be one of {', '.join(DECISIONS)} or null")
            for name in ("reviewer", "reason"):
                if not isinstance(entry.get(name), str) or not entry[name].strip():
                    raise ReviewFileError("REVIEW_FILE_INVALID", f"{where}: a decision needs a non-empty {name}")
            if entry.get("label_corrections") is not None and not isinstance(entry["label_corrections"], dict):
                raise ReviewFileError("REVIEW_FILE_INVALID", f"{where}: label_corrections must be an object")

    @property
    def entries(self) -> dict[str, dict[str, Any]]:
        return {e["review_task_id"]: e for e in self.data["tasks"]}

    def replay_record(self, cycle: int) -> dict[str, Any] | None:
        return next((r for r in self.data["replay"] if r["cycle"] == cycle), None)

    def set_replay_record(self, record: dict[str, Any]) -> None:
        self.data["replay"] = sorted([r for r in self.data["replay"] if r["cycle"] != record["cycle"]] + [record],
                                     key=lambda r: r["cycle"])

    def drop_replay_after(self, cycle: int) -> None:
        self.data["replay"] = [r for r in self.data["replay"] if r["cycle"] <= cycle]

    def upsert_pending(self, entry: dict[str, Any]) -> None:
        tasks = self.data["tasks"]
        for i, existing in enumerate(tasks):
            if existing["review_task_id"] == entry["review_task_id"]:
                if existing.get("decision") is None:
                    tasks[i] = entry
                return
        tasks.append(entry)

    def orphan(self, task_id: str, *, cycle: int, reason: str) -> None:
        entry = next(e for e in self.data["tasks"] if e["review_task_id"] == task_id)
        self.data["tasks"] = [e for e in self.data["tasks"] if e["review_task_id"] != task_id]
        self.data["orphaned"].append({**entry, "orphaned_at_cycle": cycle, "orphaned_reason": reason})

    def remove(self, task_id: str) -> None:
        self.data["tasks"] = [e for e in self.data["tasks"] if e["review_task_id"] != task_id]

    def counts(self) -> dict[str, int]:
        out = {d: 0 for d in DECISIONS} | {"undecided": 0}
        for e in self.data["tasks"]:
            out[e["decision"] or "undecided"] += 1
        return out

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


# ------------------------------------------------------------------ applying it between cycles


@dataclass
class ReviewPoint:
    cycle: int
    replay: str  # NEW | VERIFIED | RECOMPUTED
    reviewed: bool  # False after the last cycle: what is still open there counts as not accepted
    open_after: int = 0  # pre-apply tasks still open after this point
    decided: list[ReviewTask] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    orphaned: list[str] = field(default_factory=list)


class FileReviewer:
    """Applies a `ReviewFile` at the review points of one experiment run (replayed from G_0)."""

    def __init__(self, review_file: ReviewFile, *, role: ActorRole = ActorRole.CLINICAL_REVIEWER):
        self.file, self.role = review_file, role
        self._applied: list[list[str]] = []  # (task id, decision) in order of application
        self.points: list[ReviewPoint] = []

    def after_cycle(self, runner: CycleRunner, cycle: int, *, review: bool) -> ReviewPoint:
        """Check the replay of `cycle`, then (between cycles) apply its decisions / export its tasks."""
        point = ReviewPoint(cycle, self._check_replay(runner, cycle), review)
        if review:
            self._review(runner, point)
        point.open_after = sum(t.kind is ReviewTaskKind.PRE_APPLY for t in runner.reviewer().queue())
        self.points.append(point)
        return point

    def _check_replay(self, runner: CycleRunner, cycle: int) -> str:
        before = stable_hash(self._applied)
        record = {"cycle": cycle, "kg_revision": runner.graph.revision, "decisions_before": before,
                  "digest": cycle_digest(runner)}
        previous = self.file.replay_record(cycle)
        if previous is None:
            self.file.set_replay_record(record)
            return "NEW"
        if previous["decisions_before"] == before:
            if previous["digest"] != record["digest"] and not self._judged_from(cycle):
                # Nobody decided anything on this state yet (e.g. Module 3 retried a degraded mention).
                self.file.set_replay_record(record)
                self.file.drop_replay_after(cycle)
                return "RECOMPUTED"
            if previous["digest"] != record["digest"]:
                raise ReviewFileError(
                    "REPLAY_DIVERGED",
                    f"cycle {cycle} does not reproduce the recorded run (same experiment and earlier decisions, "
                    "different state). Code, a model cache or a stored input changed since the decisions were "
                    "recorded (with live Module 3: also its alignment record file); start a new decision file or "
                    "restore what changed.")
            return "VERIFIED"
        # An earlier decision changed: this and later cycles are recomputed.
        self.file.set_replay_record(record)
        self.file.drop_replay_after(cycle)
        return "RECOMPUTED"

    def _judged_from(self, cycle: int) -> bool:
        """Some reviewer decision rests on the state after `cycle` (or a later one)."""
        return any(e.get("decision") is not None and e["cycle"] >= cycle for e in self.file.data["tasks"])

    def _review(self, runner: CycleRunner, point: ReviewPoint) -> None:
        cycle, strict = point.cycle, point.replay == "VERIFIED"
        reviewer, entries, seen = runner.reviewer(), self.file.entries, set()
        for task in [t for t in reviewer.queue() if t.kind is ReviewTaskKind.PRE_APPLY]:
            seen.add(task.review_task_id)
            entry = entries.get(task.review_task_id)
            if entry is None or entry.get("decision") is None:
                self.file.upsert_pending(task_entry(runner, task, cycle))
                point.pending.append(task.review_task_id)
                continue
            if entry["cycle"] != cycle:
                if entry["decision"] == "DEFER" and entry["cycle"] < cycle:
                    continue  # deferred earlier; stays pending, not asked again
                raise ReviewFileError(
                    "REPLAY_DIVERGED",
                    f"task {task.review_task_id} is open after cycle {cycle} but its decision is recorded for cycle "
                    f"{entry['cycle']}")
            self._applied.append([task.review_task_id, entry["decision"]])
            if entry["decision"] == "DEFER":
                point.deferred.append(task.review_task_id)
                continue
            point.decided.append(reviewer.decide(
                task.review_task_id, reviewer_id=entry["reviewer"], role=self.role,
                decision=ReviewDecision(entry["decision"]), reason=entry["reason"],
                label_corrections=entry.get("label_corrections") or None))
        for task_id, entry in entries.items():
            if entry["cycle"] != cycle or task_id in seen:
                continue
            if entry.get("decision") is None:
                self.file.remove(task_id)  # an exported question nobody answered, no longer asked
                continue
            if strict:
                raise ReviewFileError(
                    "REPLAY_DIVERGED",
                    f"task {task_id} has a decision for cycle {cycle}, but the replay raised no such task")
            self.file.orphan(task_id, cycle=cycle, reason="earlier decisions changed; this task is no longer raised")
            point.orphaned.append(task_id)


# ------------------------------------------------------------------ what the reviewer reads


def task_entry(runner: CycleRunner, task: ReviewTask, cycle: int) -> dict[str, Any]:
    proposal = runner.ledger.get(task.proposal_id)
    result = runner.validations.get(task.validation_run_id)
    version = runner.upstream.get_document_version(proposal.document_version_id)
    source = runner.upstream.get_source(version.source_id) if version else None
    extraction = runner.upstream.get_extraction(proposal.extraction_run_id)
    text = runner.upstream.get_document_text(proposal.document_version_id)
    created = {p.payload["proposed_local_concept_id"]: p.payload["preferred_label"]
               for p in runner.ledger.all() if p.action is UpdateAction.CREATE_PROVISIONAL}

    def label(ref: Ref | None) -> str | None:
        return None if ref is None else _ref_label(ref, runner, extraction, created)

    spans = {s.evidence_id: s for s in (extraction.evidence_spans if extraction else [])}
    evidence = []
    for eid in proposal.evidence_ids:
        span = spans.get(eid)
        if span is None:
            evidence.append({"evidence_id": eid})
            continue
        item = {"evidence_id": eid, "document_version_id": span.document_version_id,
                "start_char": span.start_char, "end_char": span.end_char, "quote": span.quote}
        if text is not None:
            b, e = span.start_char, span.end_char
            item["context"] = (text.text[max(0, b - CONTEXT_CHARS):b] + "⟦" + text.text[b:e] + "⟧"
                               + text.text[e:e + CONTEXT_CHARS])
        evidence.append(item)
    subject, target = label(proposal.subject_ref), label(proposal.target_ref)
    change = proposal.change_type
    payload = proposal.payload
    statement = None
    if isinstance(payload.get("subject_ref"), dict) and isinstance(payload.get("object_ref"), dict) and payload.get("predicate"):
        statement = (f"{label(Ref.model_validate(payload['subject_ref']))} {payload['predicate']} "
                     f"{label(Ref.model_validate(payload['object_ref']))}"
                     + (f" ({payload.get('polarity')}, {payload.get('modality')})" if payload.get("polarity") else ""))
    return {
        "review_task_id": task.review_task_id,
        "cycle": cycle,
        "decision": None,
        "reviewer": None,
        "reason": None,
        "summary": f"{proposal.action.value}: {subject}" + (f" -> {target}" if target else ""),
        "proposal_id": proposal.proposal_id,
        "action": proposal.action.value,
        "change_type": change.value if change is not None else None,
        "risk_level": task.risk_level.value,
        "review_reasons": list(task.reasons),
        "subject": {"ref": proposal.subject_ref.key(), "label": subject},
        "target": {"ref": proposal.target_ref.key(), "label": target} if proposal.target_ref else None,
        "statement": statement,
        "payload": payload,
        "depends_on": list(proposal.depends_on),
        "document": {"document_version_id": proposal.document_version_id,
                     "source_id": version.source_id if version else None,
                     "language": version.language if version else None,
                     "trust_tier": source.trust_tier if source else None,
                     "version_status": str(version.status) if version else None},
        "evidence": evidence,
        "validation": {
            "decision": result.decision.value if result else None,
            "reasons": list(result.reasons) if result else [],
            "gates": [{"gate": g.gate.value, "status": g.status.value,
                       "disposition": g.disposition.value if g.disposition else None, "codes": g.codes}
                      for g in (result.gates if result else []) if g.codes or g.disposition is not None],
            "judge": ({"verdict": result.judge.verdict.value, "cited_evidence_ids": result.judge.cited_evidence_ids}
                      if result and result.judge else None),
        },
    }


def _ref_label(ref: Ref, runner: CycleRunner, extraction: Any, created: dict[str, str]) -> str:
    mentions = {m.mention_id: m for m in (extraction.mentions if extraction else [])}

    def surface(mention_id: str) -> str:
        m = mentions.get(mention_id)
        return m.surface if m else mention_id

    if ref.kind is RefKind.MENTION:
        m = mentions.get(ref.id)
        return f"{m.surface} [{m.entity_type}]" if m else ref.id
    if ref.kind is RefKind.CLAIM_CANDIDATE and extraction:
        c = next((c for c in extraction.claims if c.claim_candidate_id == ref.id), None)
        if c is not None:
            return f"{surface(c.subject_mention_id)} {c.predicate} {surface(c.object_mention_id)}"
    if ref.kind is RefKind.DESCRIPTION_CANDIDATE and extraction:
        d = next((d for d in extraction.descriptions if d.description_candidate_id == ref.id), None)
        if d is not None:
            return f"{surface(d.subject_mention_id)}: {d.text[:160]}"
    if ref.kind is RefKind.LOCAL_CONCEPT and ref.id in created:
        graph_label = concept_label(runner.graph.state, {"kind": ref.kind.value, "id": ref.id})
        return graph_label if graph_label != ref.id else f"{created[ref.id]} (proposed)"
    if ref.kind in (RefKind.LOCAL_CONCEPT, RefKind.MESH_RECORD):
        found = concept_label(runner.graph.state, {"kind": ref.kind.value, "id": ref.id})
        return found if found == ref.id else f"{found} ({ref.id})"
    return ref.id
