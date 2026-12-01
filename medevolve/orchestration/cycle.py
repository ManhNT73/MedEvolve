"""Update cycles t = 1, 2, ... (paper §2): G_t = M ∪ H_t over a fixed MeSH release, H_0 = ∅.

One cycle:

1. Acquisition — X_t -> B_t by content key (`batching.ContentKeyIndex`); duplicates are logged, not
   extracted. A retained record that is a new version of a known document supersedes the old version
   (Module 1 `document.version.superseded`): temporal revalidation runs before anything else.
2. Extraction — assertions with anchors (x, b, e); an extraction whose anchors are not valid spans of
   a record of B_t (0 <= b < e <= L_x, quote matches) or with an assertion without anchors is refused,
   and so is a result labelled partial (`handoff_problems`): only complete Module 2 results enter.
3. Alignment — per mention, against MeSH + the local layer of G_{t-1}.
4. Proposals — Module 4 over the whole batch on G_{t-1} (batch-level equivalence check before CREATE;
   pending duplicates become NO_OP; dependents reference concepts introduced by other proposals).
5. Sequential validation and evolution — queue = new proposals + proposals carried over (blocked,
   approved by reviewers since the last cycle, accepted-not-applied, NEEDS_MORE_EVIDENCE with new
   support). Among proposals whose dependencies are satisfied, the next one is the one with the
   earliest supporting record in acquisition order, ties by proposal id. It is validated against the
   *current* graph M ∪ H_t^(j-1); if accepted it is applied as graph version (t, j). Rejected ->
   done (its dependents are rejected by V3 when their turn comes); deferred (review / more evidence)
   -> only its dependents stay blocked.
6. Commit — H_t = H_t^(k_t); K_t is updated. After every accepted action Δ⁺/Δ⁻ are computed on the
   statement view and the graph invariants are checked (MeSH immutability, layer disjointness,
   anchor validity, redirect consistency); a violation stops the run (implementation failure).

Reviewers act between cycles (`review`); what they approve re-enters the next cycle with its
original anchors and is revalidated against the graph of that cycle.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.enums import (
    ActorRole,
    ProposalStatus,
    ReviewDecision,
    ReviewTaskKind,
)
from medevolve.domain.extraction import claim_evidence, description_evidence
from medevolve.domain.ports import DocumentVersionView, KGSnapshotReader
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.domain.state_machine import APPLICABLE
from medevolve.domain.validation import ReviewTask
from medevolve.enrichment import EnrichmentPolicyConfig, EnrichmentService
from medevolve.llm import ChatClient, ResponseCache
from medevolve.evolution.config import EvolutionPolicyConfig
from medevolve.evolution.invariants import GraphInvariantError, IncrementalInvariantChecker, check_graph_invariants
from medevolve.evolution.service import KGEvolutionService
from medevolve.evolution.statements import LocalStatementIndex, local_statements, official_statements, statement_delta
from medevolve.domain.evolution import ApplyOutcome, PatchOp
from medevolve.orchestration.batching import AcquiredRecord, ContentKeyIndex
from medevolve.persistence.graph_memory import GraphSnapshot, InMemoryGraphStore
from medevolve.persistence.memory import (
    InMemoryAuditLog,
    InMemoryOutbox,
    InMemoryProcessedEvents,
    InMemoryProposalLedger,
    InMemoryReviewRepository,
    InMemoryUpdateEventRepository,
    InMemoryUpstreamStore,
    InMemoryValidationRepository,
)
from medevolve.validation import ReviewService, SemanticJudge, ValidationPolicyConfig, ValidationService
from medevolve.validation.transitions import Clock, utc_now

S = ProposalStatus
Extractor = Callable[[AcquiredRecord], ExtractionResult | None]
Aligner = Callable[[ExtractionResult, AcquiredRecord, KGSnapshotReader], list[AlignmentResult]]
ReviewPolicy = Callable[[ReviewTask, UpdateProposal], "tuple[ReviewDecision, str] | None"]


# ------------------------------------------------------------------ module 2/3 adapters


class PrecomputedExtractor:
    """Module 2 outputs computed beforehand (fixtures, or a stored run replayed)."""

    def __init__(self, extractions: Iterable[ExtractionResult]):
        self._by_record = {e.document_version_id: e for e in extractions}

    def add(self, extraction: ExtractionResult) -> None:
        self._by_record[extraction.document_version_id] = extraction

    def __call__(self, record: AcquiredRecord) -> ExtractionResult | None:
        return self._by_record.get(record.record_id)


class PrecomputedAligner:
    """Module 3 outputs computed beforehand, keyed by extraction run."""

    def __init__(self, alignments_by_extraction: dict[str, list[AlignmentResult]]):
        self._by_extraction = alignments_by_extraction

    def __call__(self, extraction: ExtractionResult, record: AcquiredRecord, kg: KGSnapshotReader) -> list[AlignmentResult]:
        return list(self._by_extraction.get(extraction.extraction_run_id, []))


class ServiceAligner:
    """Module 3 run live against G_{t-1} (one `AlignmentService` per KG revision).

    `records` (an `AlignmentRecordStore`) keeps decisions between experiment replays, namespaced by
    the content of the graph read: a replayed cycle gets its recorded decisions back without a model
    call, and a graph reached through other reviewer decisions never reuses them. `stats` counts
    mentions answered from records (`replayed`) and decided now (`computed`).
    """

    def __init__(self, mesh: Any, *, config: Any = None, adjudicator: Any = None, records: Any = None,
                 max_workers: int = 1):
        from medevolve.persistence.memory import InMemoryAlignmentRepository

        self.mesh, self.config, self.adjudicator, self.records = mesh, config, adjudicator, records
        self.max_workers = max_workers  # mentions of one document decided in parallel (AlignmentService)
        self.repository, self.outbox = InMemoryAlignmentRepository(), InMemoryOutbox()
        self._service: Any = None
        self._graph: Any = None
        self._digest: str | None = None
        self._digest_of: Any = None
        self._digest_revision: int | None = None
        self.stats = {"replayed": 0, "computed": 0}

    def __call__(self, extraction: ExtractionResult, record: AcquiredRecord, kg: KGSnapshotReader) -> list[AlignmentResult]:
        from medevolve.alignment import AlignmentService

        if self.records is not None:
            from medevolve.persistence.alignment_records import graph_content_digest

            # The documents of a cycle all read the same snapshot object of G_{t-1}: its digest (a scan
            # of the whole local layer) is computed once. The object is kept, so its id is not reused.
            if self._digest_of is not kg or self._digest_revision != kg.revision:
                self._digest, self._digest_of, self._digest_revision = graph_content_digest(kg), kg, kg.revision
            graph = self._digest
        else:
            graph = kg.revision
        if self._service is None or self._graph != graph:
            repository = self.records.view(graph) if self.records is not None else self.repository
            self._service = AlignmentService(self.mesh, kg, repository, self.outbox, config=self.config,
                                             adjudicator=self.adjudicator, max_workers=self.max_workers)
            self._graph = graph
        repository = self._service.repository
        before = (getattr(repository, "replayed", 0), getattr(repository, "created", 0))
        results = list(self._service.align_document_extraction(extraction, document_text=record.text).results)
        if self.records is not None:
            self.stats["replayed"] += repository.replayed - before[0]
            self.stats["computed"] += repository.created - before[1]
        return results


def approve_all(task: ReviewTask, proposal: UpdateProposal) -> tuple[ReviewDecision, str]:
    """Review policy for demos/ablations only: approve every pre-apply task."""
    return ReviewDecision.APPROVE, "approve-all review policy (not a clinical judgement)"


# ------------------------------------------------------------------ handoff + anchors


def handoff_problems(extraction: ExtractionResult) -> list[str]:
    """Module 2 hands over complete results only (spec M2 §4.17, `publish_partial_results=false`).

    The 2.0 contract already refuses unresolved units and a non-PASS gate (`RESULT_NOT_COMPLETE`); a
    result labelled partial (e.g. a demo assembled from the staged units of a run still in review)
    is refused here, so no path — store, stream file or fixture — feeds a partial result to modules 3–6.
    """
    return [f"EXTRACTION_PARTIAL:{note.split(':', 1)[0].strip()}" for note in extraction.uncertainty_notes
            if note.strip().upper().startswith("PARTIAL")]



def anchor_problems(extraction: ExtractionResult, record: AcquiredRecord) -> list[str]:
    """Paper §2: every assertion has a non-empty anchor set π(a) ⊆ P_t, P_t = {(x, b, e) | x ∈ B_t,
    0 <= b < e <= L_x}. Offsets are code points into the record's normalized text."""
    problems: list[str] = []
    if extraction.document_version_id != record.record_id:
        problems.append("EXTRACTION_FOR_OTHER_RECORD")
    for span in extraction.evidence_spans:
        if span.document_version_id != record.record_id:
            problems.append(f"ANCHOR_OUTSIDE_RECORD:{span.evidence_id}")
        elif not (0 <= span.start_char < span.end_char <= record.length):
            problems.append(f"ANCHOR_OUT_OF_RANGE:{span.evidence_id}")
        elif record.text[span.start_char : span.end_char] != span.quote:
            problems.append(f"ANCHOR_QUOTE_MISMATCH:{span.evidence_id}")
    known = {s.evidence_id for s in extraction.evidence_spans}
    for mention in extraction.mentions:
        if not mention.evidence_ids or not set(mention.evidence_ids) <= known:
            problems.append(f"ASSERTION_WITHOUT_ANCHOR:{mention.mention_id}")
    for d in extraction.descriptions:
        if not description_evidence(d) or not set(description_evidence(d)) <= known:
            problems.append(f"ASSERTION_WITHOUT_ANCHOR:{d.description_candidate_id}")
    for c in extraction.claims:
        if not claim_evidence(c) or not set(claim_evidence(c)) <= known:
            problems.append(f"ASSERTION_WITHOUT_ANCHOR:{c.claim_candidate_id}")
    return problems


# ------------------------------------------------------------------ report


@dataclass
class CycleStep:
    proposal_id: str
    action: str
    change_type: str | None
    # ACCEPTED (applied as (t, j)) | REJECTED | DEFERRED | NO_CHANGE (accepted, nothing to write)
    # | ALREADY_APPLIED | APPLY_CONFLICT | APPLY_UNPROCESSABLE | APPLY_FAILED
    outcome: str
    status: str
    graph_revision: int
    graph_version: tuple[int, int] | None = None
    validation_run_id: str | None = None
    update_event_id: str | None = None
    codes: list[str] = field(default_factory=list)
    # |Δ+|, |Δ-| on the statement view (paper Eq. 2), for accepted actions.
    delta: dict[str, int] | None = None
    invariants_checked: bool = False


@dataclass
class CycleReport:
    cycle: int
    acquired: int
    batch: list[str]
    duplicates: list[dict[str, str]]
    revision_before: int
    superseded: list[tuple[str, str]] = field(default_factory=list)
    temporal_marks: list[str] = field(default_factory=list)
    refused_extractions: dict[str, list[str]] = field(default_factory=dict)
    new_proposals: int = 0
    steps: list[CycleStep] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    revision_after: int = 0
    invariant_checks: int = 0

    @property
    def accepted(self) -> int:
        """k_t: accepted actions of the cycle."""
        return sum(s.outcome == "ACCEPTED" for s in self.steps)

    def summary(self) -> dict[str, Any]:
        outcomes: dict[str, int] = {}
        for s in self.steps:
            outcomes[s.outcome] = outcomes.get(s.outcome, 0) + 1
        return {
            "cycle": self.cycle, "acquired": self.acquired, "batch": len(self.batch),
            "duplicates": len(self.duplicates), "superseded": len(self.superseded),
            "refused_extractions": len(self.refused_extractions), "new_proposals": self.new_proposals,
            "processed": len(self.steps), "outcomes": dict(sorted(outcomes.items())), "k_t": self.accepted,
            "blocked": len(self.blocked), "revision": [self.revision_before, self.revision_after],
            "invariant_checks": self.invariant_checks,
        }


# ------------------------------------------------------------------ runner


class CycleRunner:
    def __init__(
        self,
        *,
        graph: InMemoryGraphStore,
        upstream: InMemoryUpstreamStore,
        extractor: Extractor,
        aligner: Aligner,
        enrichment_config: EnrichmentPolicyConfig | None = None,
        validation_config: ValidationPolicyConfig | None = None,
        evolution_config: EvolutionPolicyConfig | None = None,
        judge: SemanticJudge | None = None,
        enrichment_chat_client: ChatClient | None = None,
        enrichment_cache: ResponseCache | None = None,
        index: ContentKeyIndex | None = None,
        check_invariants: bool = True,
        track_statements: bool = True,
        clock: Clock = utc_now,
        judge_workers: int = 1,
    ):
        self.graph, self.upstream = graph, upstream
        # > 1: the V4 judge answers of a cycle's queue are fetched in parallel before the sequential
        # validation (`ValidationService.prefetch_judgements`); decisions and their order do not change.
        self.judge_workers = judge_workers
        self.extractor, self.aligner = extractor, aligner
        self.enrichment_config = enrichment_config
        # Module 4 agent (when `enrichment_config.agent` is set): model client + answer cache shared by
        # every cycle; the call budget is per batch (one EnrichmentService per cycle).
        self.enrichment_chat_client, self.enrichment_cache = enrichment_chat_client, enrichment_cache
        self.validation_config = validation_config or ValidationPolicyConfig()
        self.judge = judge
        self.index = index or ContentKeyIndex()
        self.check_invariants, self.track_statements, self.clock = check_invariants, track_statements, clock
        self.ledger, self.outbox, self.processed = InMemoryProposalLedger(), InMemoryOutbox(), InMemoryProcessedEvents()
        self.validations, self.reviews, self.audit = (
            InMemoryValidationRepository(), InMemoryReviewRepository(), InMemoryAuditLog())
        self.update_events = InMemoryUpdateEventRepository()
        self.writer = KGEvolutionService(
            graph=graph, ledger=self.ledger, upstream=upstream, validations=self.validations, reviews=self.reviews,
            audit=self.audit, events=self.update_events, outbox=self.outbox, processed=self.processed,
            config=evolution_config, clock=clock)
        # M is fixed for the run; a MeSH import is a separate job that re-pins it (`repin_mesh`).
        self.mesh_baseline = official_statements(graph.state)
        self.records: dict[str, AcquiredRecord] = {}
        # (record id, mention id) -> the alignment used (A_align is computed on these).
        self.alignment_log: dict[tuple[str, str], AlignmentResult] = {}
        self.reports: list[CycleReport] = []
        self._snapshot: GraphSnapshot | None = None
        # Kept up to date from the commits' ops instead of a scan of the whole local layer per step (a
        # seeded layer such as VietMedKG is ~200k entries: ~3 s per scan). `verify_incremental` re-derives
        # all three from scratch at the end of each cycle and fails on any difference.
        self._statements: LocalStatementIndex | None = None
        self._invariants: IncrementalInvariantChecker | None = None
        self._invariants_revision = graph.revision
        self.verify_incremental = True
        # optional callback for progress lines of the sequential loop (e.g. `print` in scripts/run_live.py)
        self.progress: Callable[[str], None] | None = None

    # -------------------------------------------------------------- helpers

    def _ops_since(self, revision: int) -> list[PatchOp] | None:
        """Resolved ops of the commits from `revision` to now (None: not derivable, rebuild)."""
        if revision == self.graph.revision:
            return []
        commits = self.graph.commits_since(revision)
        if not commits or commits[0].revision_before != revision or commits[-1].revision_after != self.graph.revision:
            return None
        if any(a.revision_after != b.revision_before for a, b in zip(commits, commits[1:])):
            return None
        return [op for c in commits for op in c.ops]

    def snapshot(self) -> GraphSnapshot:
        if self._snapshot is None:
            self._snapshot = self.graph.snapshot()
        elif self._snapshot.revision != self.graph.revision:
            ops = self._ops_since(self._snapshot.revision)
            self._snapshot = (self.graph.snapshot() if ops is None
                              else GraphSnapshot.advance(self._snapshot, self.graph.state, ops))
        return self._snapshot

    def _statement_index(self) -> LocalStatementIndex:
        """H_t at the current revision (catches up with commits made outside `_process`)."""
        index = self._statements
        if index is not None and index.revision != self.graph.revision:
            ops = self._ops_since(index.revision)
            if ops is None:
                index = None
            else:
                index.advance(self.graph.state, ops)
        if index is None:
            index = self._statements = LocalStatementIndex(self.graph.state)
        return index

    def _check_invariants_since(self, revision: int) -> list[Any]:
        """Invariant violations of the current graph, given the graph at `revision` satisfied them."""
        ops = self._ops_since(revision)
        if self._invariants is None or ops is None:
            self._invariants = IncrementalInvariantChecker(self.graph.state, mesh_baseline=self.mesh_baseline,
                                                           upstream=self.upstream)
            violations = check_graph_invariants(self.graph.state, mesh_baseline=self.mesh_baseline, upstream=self.upstream)
        else:
            violations = self._invariants.check(self.graph.state, ops)
        self._invariants_revision = self.graph.revision
        return violations

    def verify_incremental_state(self, where: str) -> None:
        """The incremental H_t, snapshot and invariant checks against a full recomputation."""
        state = self.graph.state
        if self.check_invariants:
            violations = check_graph_invariants(state, mesh_baseline=self.mesh_baseline, upstream=self.upstream)
            if violations:
                raise GraphInvariantError(violations, where=where)
        if self.track_statements and self._statements is not None:
            if self._statement_index().statements() != local_statements(state):
                raise GraphInvariantError([], where=f"{where}: incremental H_t differs from a full recomputation")
        if self._snapshot is not None and self.snapshot().index_state() != GraphSnapshot(state).index_state():
            raise GraphInvariantError([], where=f"{where}: incremental snapshot differs from a full rebuild")

    def validator(self) -> ValidationService:
        return ValidationService(
            kg=self.snapshot(), ledger=self.ledger, upstream=self.upstream, validations=self.validations,
            reviews=self.reviews, audit=self.audit, outbox=self.outbox, processed=self.processed,
            config=self.validation_config, judge=self.judge, clock=self.clock)

    def reviewer(self) -> ReviewService:
        return ReviewService(ledger=self.ledger, validations=self.validations, reviews=self.reviews,
                             audit=self.audit, outbox=self.outbox, clock=self.clock)

    def repin_mesh(self) -> None:
        """After a MeSH import (MeshSyncService) the official layer has a new baseline."""
        self.mesh_baseline = official_statements(self.graph.state)
        self._invariants = None  # rebuilt with the new baseline on the next check

    def _order_key(self, record_id: str) -> tuple[str, str]:
        record = self.records.get(record_id)
        return record.order_key if record else ("￿", record_id)

    def _priority(self, proposal: UpdateProposal) -> tuple[tuple[str, str], str]:
        """Earliest supporting record under the acquisition ordering, then the proposal id."""
        supporting = {proposal.document_version_id}
        supporting |= {d.document_version_id for d in self.ledger.find_duplicates_of(proposal.proposal_id)}
        return min(self._order_key(r) for r in supporting), proposal.proposal_id

    def _priorities(self, proposal_ids: Iterable[str]) -> dict[str, tuple[tuple[str, str], str]]:
        """`_priority` for every known proposal in `proposal_ids`, with one pass over the ledger."""
        duplicates: dict[str, set[str]] = {}
        for p in self.ledger.all():
            original = p.payload.get("duplicate_of_proposal_id")
            if original:
                duplicates.setdefault(original, set()).add(p.document_version_id)
        out: dict[str, tuple[tuple[str, str], str]] = {}
        for pid in proposal_ids:
            proposal = self.ledger.get(pid)
            if proposal is None:
                continue  # unknown to the ledger: never ready, reported as blocked (as before)
            supporting = {proposal.document_version_id} | duplicates.get(pid, set())
            out[pid] = min(self._order_key(r) for r in supporting), pid
        return out

    # -------------------------------------------------------------- cycle

    def run_cycle(self, acquired: Iterable[AcquiredRecord], *, cycle: int | None = None) -> CycleReport:
        t = cycle if cycle is not None else len(self.reports) + 1
        acquired = list(acquired)
        batch = self.index.plan(t, acquired)
        report = CycleReport(
            cycle=t, acquired=len(acquired), batch=batch.record_ids,
            duplicates=[{"record_id": d.record_id, "copy_of": d.canonical_record_id, "reason": d.reason,
                         "source_id": d.source_id} for d in batch.duplicates],
            revision_before=self.graph.revision,
        )

        # 1. register B_t (document versions + normalized text); revisions supersede older versions.
        for record in batch.records:
            self._register(record, report)

        # 2-3. extraction and alignment on G_{t-1}.
        kg = self.snapshot()
        items: list[tuple[ExtractionResult, list[AlignmentResult]]] = []
        for record in batch.records:
            extraction = self.extractor(record)
            if extraction is None:
                report.refused_extractions[record.record_id] = ["NO_EXTRACTION"]
                continue
            problems = handoff_problems(extraction) or anchor_problems(extraction, record)
            if problems:
                report.refused_extractions[record.record_id] = problems
                continue
            alignments = self.aligner(extraction, record, kg)
            self.upstream.add_extraction(extraction)
            for a in alignments:
                self.upstream.add_alignment(a)
                self.alignment_log[(record.record_id, a.mention_id)] = a
            items.append((extraction, alignments))

        # 4. proposals for the whole batch on G_{t-1}.
        known = {p.proposal_id for p in self.ledger.all()}
        EnrichmentService(kg, self.ledger, self.outbox, config=self.enrichment_config,
                          chat_client=self.enrichment_chat_client, cache=self.enrichment_cache).propose_batch(items)
        new = [p for p in self.ledger.all() if p.proposal_id not in known]
        report.new_proposals = len(new)

        # 5. sequential validation + application in dependency order.
        queue = self._queue(new)
        deps = self.validator()
        if self.judge_workers > 1:
            deps.prefetch_judgements(sorted(queue), max_workers=self.judge_workers)
        # Each step takes, among the queued proposals that are not blocked, the one with the smallest
        # `_priority`. Priorities are fixed during the loop (no proposal is created here, so the
        # duplicates behind them do not change): they sit in a heap. A proposal found blocked is
        # parked and looked at again after every step, since any step may unblock it. Same order as
        # taking the min over all unblocked proposals each step, without the O(N^2 * ledger) scans.
        priority = self._priorities(queue)
        heap = [(priority[pid], pid) for pid in queue if pid in priority]
        heapq.heapify(heap)
        parked: list[str] = []
        j = 0
        while True:
            proposal = None
            while heap:
                _, pid = heapq.heappop(heap)
                candidate = self.ledger.get(pid)
                if deps.is_blocked(candidate):
                    parked.append(pid)
                else:
                    proposal = candidate
                    break
            if proposal is None:
                break
            queue.discard(proposal.proposal_id)
            step = self._process(proposal, t, j)
            if step.outcome == "ACCEPTED":
                j += 1
            report.steps.append(step)
            report.invariant_checks += step.invariants_checked
            if self.progress is not None and len(report.steps) % 500 == 0:
                self.progress(f"cycle {t}: {len(report.steps)} proposal(s) processed, {len(queue)} queued "
                              f"({len(parked)} blocked), {j} applied")
            if parked:
                still: list[str] = []
                for pid in parked:
                    if deps.is_blocked(self.ledger.get(pid)):
                        still.append(pid)
                    else:
                        heapq.heappush(heap, (priority[pid], pid))
                parked = still
        report.blocked = sorted(queue)
        if self.verify_incremental and self.graph.revision != report.revision_before:
            self.verify_incremental_state(f"end of cycle {t}")

        # 6. commit H_t, K_t.
        self.index.commit(batch)
        report.revision_after = self.graph.revision
        self.reports.append(report)
        return report

    def review(self, policy: ReviewPolicy, *, reviewer_id: str) -> list[ReviewTask]:
        """Reviewers between cycles: decide the open pre-apply tasks with `policy` (None = leave open)."""
        reviewer, decided = self.reviewer(), []
        tasks = [t for t in reviewer.queue() if t.kind is ReviewTaskKind.PRE_APPLY]
        prepare = getattr(policy, "prepare", None)
        if prepare is not None:  # e.g. ConceptCheckReviewer: one batched model check for the whole round
            prepare([(t, self.ledger.get(t.proposal_id)) for t in tasks])
        for task in tasks:
            proposal = self.ledger.get(task.proposal_id)
            choice = policy(task, proposal) if proposal is not None else None
            if choice is None:
                continue
            decision, reason = choice
            decided.append(reviewer.decide(task.review_task_id, reviewer_id=reviewer_id,
                                           role=ActorRole.CLINICAL_REVIEWER, decision=decision, reason=reason))
        return decided

    # -------------------------------------------------------------- internals

    def _register(self, record: AcquiredRecord, report: CycleReport) -> None:
        older = [
            r for r in self.records.values()
            if r.document_id == record.document_id and r.record_id != record.record_id and r.order_key < record.order_key
            and (v := self.upstream.get_document_version(r.record_id)) is not None and v.status == "CURRENT"
        ]
        self.records[record.record_id] = record
        self.upstream.add_document_version(DocumentVersionView(
            record.record_id, record.document_id, record.source_id, record.language, "CURRENT"))
        self.upstream.add_document_text(record.record_id, record.text)
        for old in older:
            # Module 1 `document.version.superseded` (§4.11): temporal validity of what rests on it.
            self.upstream.set_version_status(old.record_id, "SUPERSEDED", superseded_by=record.record_id)
            event = {"event_type": "document.version.superseded",
                     "event_id": f"evt_superseded:{old.record_id}:{record.record_id}",
                     "previous_document_version_id": old.record_id, "document_version_id": record.record_id}
            self.validator().on_document_event(event)
            for e in [e["payload"] for e in self.outbox.events if e["event_type"] == "kg.revalidation.requested"]:
                mark = self.writer.handle_revalidation_requested(e)
                if mark.update_event is not None and mark.update_event.update_event_id not in report.temporal_marks:
                    report.temporal_marks.append(mark.update_event.update_event_id)
            report.superseded.append((old.record_id, record.record_id))

    def _queue(self, new: list[UpdateProposal]) -> set[str]:
        queue = {p.proposal_id for p in new}
        fresh_support: set[str] = set()
        for p in new:
            if p.payload.get("duplicate_of_proposal_id"):
                fresh_support.add(p.payload["duplicate_of_proposal_id"])
        fresh_dedup = {p.dedup_key for p in new if p.dedup_key}
        for p in self.ledger.all():
            if p.proposal_id in queue:
                continue
            carried = (
                p.status is S.READY_FOR_VALIDATION  # blocked in an earlier cycle
                # approved by reviewers since: re-enters with its original anchors, revalidated
                or (p.status is S.APPROVED_BY_HUMAN and p.mutates_kg)
                or (p.status is S.ACCEPTED and p.mutates_kg)  # accepted but not applied (e.g. conflict)
                or (p.status is S.NEEDS_MORE_EVIDENCE and (p.proposal_id in fresh_support or p.dedup_key in fresh_dedup))
            )
            if carried:
                queue.add(p.proposal_id)
        return queue

    def _process(self, proposal: UpdateProposal, t: int, j: int) -> CycleStep:
        outcome = self.validator().validate(proposal.proposal_id, reason=f"cycle {t}")
        current, result = outcome.proposal, outcome.result
        step = CycleStep(
            proposal_id=current.proposal_id, action=current.action.value,
            change_type=current.change_type.value if current.change_type else None,
            outcome="DEFERRED", status=current.status.value, graph_revision=self.graph.revision,
            validation_run_id=result.validation_run_id, codes=list(result.reasons),
        )
        if current.status is S.REJECTED:
            step.outcome = "REJECTED"
            return step
        if current.status not in APPLICABLE:
            return step  # PENDING_REVIEW / NEEDS_MORE_EVIDENCE: deferred, only dependents wait
        if not current.mutates_kg:
            step.outcome = "NO_CHANGE"
            return step

        statements = self._statement_index() if self.track_statements else None
        checked_at = self._invariants_revision
        applied = self.writer.apply(
            current.proposal_id, expected_kg_revision=self.graph.revision,
            validation_run_id=result.validation_run_id, idempotency_key=current.idempotency_key,
            graph_version=(t, j + 1),
        )
        step.status = (self.ledger.get(current.proposal_id) or current).status.value
        step.graph_revision = self.graph.revision
        if applied.outcome is ApplyOutcome.ALREADY_APPLIED:
            step.outcome = "ALREADY_APPLIED"
            return step
        if applied.outcome is not ApplyOutcome.APPLIED:
            step.outcome = f"APPLY_{applied.outcome.value}"
            step.codes = list(applied.codes)
            return step
        step.outcome = "ACCEPTED"
        step.graph_version = (t, j + 1)
        step.update_event_id = applied.update_event.update_event_id if applied.update_event else None
        if statements is not None:
            ops = self._ops_since(statements.revision)
            if ops is None:  # not derivable from commits: full recomputation (old path)
                before = statements.statements()
                self._statements = None
                delta = statement_delta(before, self._statement_index().statements())
            else:
                delta = statements.advance(self.graph.state, ops)
            if not (delta.disjoint and delta.local_only):
                raise GraphInvariantError([], where=f"({t},{j + 1}): Δ+ and Δ- must be disjoint local statements")
            step.delta = delta.summary()
        if self.check_invariants:
            violations = self._check_invariants_since(checked_at)
            if violations:
                raise GraphInvariantError(violations, where=f"graph version ({t},{j + 1})")
            step.invariants_checked = True
        return step
