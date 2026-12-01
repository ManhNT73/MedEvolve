"""Module 3 service: mention -> candidates -> adjudication -> invariants -> AlignmentResult.

Consumes `extraction.completed` (§12.1), publishes `alignment.completed`. One service instance per
batch: the MeSH snapshot, the KG revision and therefore the candidate index are fixed for the
whole batch (§16.4 note).

Guarantees:
  * The MeSH snapshot used must be the one the KG projection is built on; otherwise no alignment.
  * `alignment_key` hashes every input of a decision (request fingerprint, MeSH digest, KG
    revision, retrieval config, adjudicator identity incl. model/prompt hash, policy). The same key
    replays the stored result without calling a model; `alignment_run_id = uuid5(alignment_key)`.
  * Every verdict passes `enforce_invariants` before it is stored.
  * `alignment.completed` is published only when every mention of the extraction run has a result;
    its id is derived from the exact set of runs, so re-publishing is deduplicated downstream.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from medevolve.alignment.adjudication import (
    Adjudication,
    AdjudicationFailed,
    Adjudicator,
    RuleAdjudicator,
    enforce_invariants,
)
from medevolve.alignment.config import AgentConfig, AlignmentPolicyConfig
from medevolve.alignment.embedding import Embedder
from medevolve.alignment.inputs import (
    AlignmentRequest,
    context_window,
    requests_from_document_extraction,
)
from medevolve.alignment.records import AgentStep, AlignmentRunRecord, RetrievalLog
from medevolve.alignment.retrieval import Candidate, CandidateIndex, Query
from medevolve.alignment.translation import QueryTranslator, TranslationFailed, TranslationItem
from medevolve.domain.enums import AlignmentStatus, MappingType
from medevolve.domain.errors import StaleSnapshotError
from medevolve.domain.events import ALIGNMENT_COMPLETED, AlignmentCompleted
from medevolve.domain.hashing import alignment_run_id_from_key, event_id_for, stable_hash
from medevolve.domain.ports import AlignmentKGReader, AlignmentRepository, Outbox, ProcessedEvents
from medevolve.domain.schemas import AlignmentCandidate, AlignmentResult
from medevolve.llm import ChatClient, ResponseCache
from medevolve.mesh.snapshot import MeshSnapshot

if TYPE_CHECKING:
    from medevolve.extraction.models import ExtractionResult as DocumentExtraction


@dataclass(frozen=True)
class AlignmentFailure:
    mention_id: str
    code: str
    retryable: bool
    steps: tuple[AgentStep, ...] = ()


@dataclass
class AlignmentBatchResult:
    extraction_run_id: str
    document_version_id: str
    results: list[AlignmentResult] = field(default_factory=list)
    new_records: list[AlignmentRunRecord] = field(default_factory=list)
    replayed_run_ids: list[str] = field(default_factory=list)
    failures: list[AlignmentFailure] = field(default_factory=list)
    event: AlignmentCompleted | None = None

    @property
    def complete(self) -> bool:
        return not self.failures


def build_adjudicator(
    config: AlignmentPolicyConfig, *, chat_client: ChatClient | None = None, cache: ResponseCache | None = None
) -> Adjudicator:
    if config.adjudication.kind == "rule":
        return RuleAdjudicator(config)
    from medevolve.alignment.agent import LLMAlignmentAgent

    return LLMAlignmentAgent(chat_client or build_chat_client(config.adjudication.agent), config, cache=cache)


def build_chat_client(agent: AgentConfig) -> ChatClient:
    """Client for `adjudication.agent`: an OpenAI-compatible endpoint (OpenRouter by default, or
    `base_url`, e.g. a local router). The key comes from the env var `api_key_env`."""
    from medevolve.llm import chat_client_for

    return chat_client_for(agent)


class AlignmentService:
    def __init__(
        self,
        mesh: MeshSnapshot,
        kg: AlignmentKGReader,
        repository: AlignmentRepository,
        outbox: Outbox,
        *,
        config: AlignmentPolicyConfig | None = None,
        adjudicator: Adjudicator | None = None,
        embedder: Embedder | None = None,
        chat_client: ChatClient | None = None,
        cache: ResponseCache | None = None,
        max_workers: int = 1,
    ):
        if mesh.snapshot_id != kg.mesh_snapshot_id:
            raise StaleSnapshotError(
                f"MeSH snapshot {mesh.snapshot_id} is not the one KG r{kg.revision} is built on "
                f"({kg.mesh_snapshot_id}); align against the KG's snapshot"
            )
        self.config = config or AlignmentPolicyConfig()
        self.mesh = mesh
        self.kg = kg
        self.repository = repository
        self.outbox = outbox
        self.index = CandidateIndex(mesh, kg, self.config.retrieval, embedder=embedder)
        self.rule = RuleAdjudicator(self.config)
        self.adjudicator = adjudicator or build_adjudicator(self.config, chat_client=chat_client, cache=cache)
        self._index_identity = self.index.identity()
        # Mentions of one batch read the same index and KG snapshot, so they can be decided in parallel
        # (`max_workers` > 1: only wall time changes; keys, records and the result order do not).
        self.max_workers = max(1, int(max_workers))
        self._repo_lock = threading.Lock()
        self._unanswered: set[TranslationItem] = set()

    # ------------------------------------------------------------ batches

    def align_document_extraction(
        self, result: DocumentExtraction, *, document_text: str | None = None
    ) -> AlignmentBatchResult:
        """Module 2 `ExtractionResult` 2.0 (already checked with `validate_completed`)."""
        requests = requests_from_document_extraction(
            result, document_text=document_text, max_context_chars=self.config.adjudication.agent.max_context_chars
        )
        return self.align_requests(
            requests, extraction_run_id=result.extraction_run_id,
            document_version_id=result.document_version_id, extraction_schema_version="2.0",
        )

    def align_requests(
        self,
        requests: list[AlignmentRequest],
        *,
        extraction_run_id: str,
        document_version_id: str,
        extraction_schema_version: str = "2.0",
    ) -> AlignmentBatchResult:
        batch = AlignmentBatchResult(extraction_run_id, document_version_id)
        for request in requests:
            if request.extraction_run_id != extraction_run_id:
                raise ValueError(f"request for mention {request.mention_id} belongs to another extraction run")
        self._prefetch_translations(requests)
        outcomes = self._align_all(requests)
        for request, outcome in zip(requests, outcomes):
            if isinstance(outcome, AdjudicationFailed):
                exc = outcome
                batch.failures.append(AlignmentFailure(request.mention_id, exc.code, exc.retryable, tuple(exc.steps)))
                continue
            record, created = outcome
            batch.results.append(record.result)
            if created:
                batch.new_records.append(record)
            else:
                batch.replayed_run_ids.append(record.result.alignment_run_id)
        if batch.complete:
            batch.event = self._publish(batch, extraction_schema_version)
        return batch

    def consume_extraction_completed(
        self,
        event_id: str,
        result: DocumentExtraction,
        processed: ProcessedEvents,
        *,
        document_text: str | None = None,
        consumer: str = "alignment-worker",
    ) -> AlignmentBatchResult | None:
        """At-least-once consumer of `extraction.completed` (§13.2).

        `result` must already have passed Module 2's `validate_completed` (schema, result hash,
        identity, spans). A redelivered event is skipped; the event is marked processed only once
        every mention has a stored result, so a partial failure is retried on redelivery (stored
        runs replay without new model calls).
        """
        if processed.is_processed(consumer, event_id):
            return None
        batch = self.align_document_extraction(result, document_text=document_text)
        if batch.complete:
            processed.mark_processed(consumer, event_id)
        return batch

    def _align_safe(self, request: AlignmentRequest) -> tuple[AlignmentRunRecord, bool] | AdjudicationFailed:
        try:
            return self.align_one(request)
        except AdjudicationFailed as exc:
            return exc

    def _align_all(self, requests: list[AlignmentRequest]) -> list[tuple[AlignmentRunRecord, bool] | AdjudicationFailed]:
        """`align_one` for every request, in order. With `max_workers` > 1 the first request of each
        alignment key runs in a thread pool; repeats of a key run afterwards and replay its record, as
        they would sequentially."""
        if self.max_workers == 1 or len(requests) < 2:
            return [self._align_safe(r) for r in requests]
        keys = [self.alignment_key(r) for r in requests]
        leaders = [i for i, k in enumerate(keys) if keys.index(k) == i]
        outcomes: dict[int, tuple[AlignmentRunRecord, bool] | AdjudicationFailed] = {}
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(leaders))) as pool:
            for i, outcome in zip(leaders, pool.map(self._align_safe, [requests[i] for i in leaders])):
                outcomes[i] = outcome
        for i, request in enumerate(requests):
            if i not in outcomes:
                outcomes[i] = self._align_safe(request)
        return [outcomes[i] for i in range(len(requests))]

    # --------------------------------------------------------- one mention

    def alignment_key(self, request: AlignmentRequest) -> str:
        return stable_hash(
            {
                "schema_version": "1.0",
                "request": request.fingerprint(),
                "index": self._index_identity,
                "adjudicator": self.adjudicator.identity(),
                "policy_version": self.config.policy_version,
                "config_hash": self.config.config_hash(),
            }
        )

    def align_one(self, request: AlignmentRequest) -> tuple[AlignmentRunRecord, bool]:
        key = self.alignment_key(request)
        with self._repo_lock:
            existing = self.repository.get_by_key(key)
        if existing is not None:
            return existing, False

        queries = [Query(text=request.surface, origin="MENTION", lang=request.language)]
        queries += [Query(text=e.surface, origin="EXPANSION", lang=request.language) for e in request.expansions]
        cross_lingual = self.index.embedder is not None
        translation_codes: list[str] = []
        if self._needs_translation(request):
            try:
                terms = self._translation_for(request)
            except TranslationFailed as exc:
                if self.config.adjudication.on_failure != "DEGRADE":
                    raise AdjudicationFailed(exc.code, retryable=True) from exc
                translation_codes = ["QUERY_TRANSLATION_FAILED", exc.code]
            else:
                # English terms only feed retrieval; identity evidence stays the mention's own surface.
                queries += [Query(text=t, origin="TRANSLATION", lang="en") for t in terms]
                cross_lingual = True
        found, trace = self.index.search(queries, mention_language=request.language)
        shortlist = self.index.shortlist(found)

        try:
            adj = self.adjudicator.adjudicate(request, shortlist, self.index, cross_lingual=cross_lingual)
        except AdjudicationFailed as exc:
            if self.config.adjudication.on_failure != "DEGRADE" or isinstance(self.adjudicator, RuleAdjudicator):
                raise
            adj = self.rule.adjudicate(request, shortlist, self.index, cross_lingual=cross_lingual)
            adj = replace(
                adj, status=AlignmentStatus.DEGRADED, requires_review=True, steps=list(exc.steps),
                reason_codes=[*adj.reason_codes, "ADJUDICATOR_FAILED", exc.code],
            )

        considered = shortlist + adj.extra_candidates
        if any(s.action == "SEARCH" for s in adj.steps):
            cross_lingual = True
        adj = enforce_invariants(
            adj, request, considered, self.config,
            cross_lingual=cross_lingual, official_language_covered=self.index.covers_language(request.language),
        )
        if request.language not in {lang.value for lang in self.config.supported_languages}:
            adj = replace(adj, requires_review=True, reason_codes=[*adj.reason_codes, "UNSUPPORTED_LANGUAGE"])
        if translation_codes:
            adj = replace(adj, reason_codes=list(dict.fromkeys([*adj.reason_codes, *translation_codes])))

        result = self._result(key, request, considered, adj)
        record = AlignmentRunRecord(
            alignment_key=key,
            request=request,
            result=result,
            index_identity=self._index_identity,
            adjudicator_identity=self.adjudicator.identity(),
            policy_version=self.config.policy_version,
            retrieval=RetrievalLog(
                queries=[{"text": q.text, "origin": q.origin, "lang": q.lang} for q in trace.queries],
                hits_per_method=trace.hits_per_method,
                candidate_uris=list(trace.candidate_uris),
            ),
            steps=adj.steps,
        )
        with self._repo_lock:
            return self.repository.save(record)

    # ------------------------------------------------------ query translation

    @property
    def translator(self) -> QueryTranslator | None:
        return getattr(self.adjudicator, "translator", None)

    def _needs_translation(self, request: AlignmentRequest) -> bool:
        """vi/zh mentions: MeSH has no terms in their language (unless the snapshot carries a translation)."""
        return self.translator is not None and not self.index.covers_language(request.language)

    def _translation_item(self, request: AlignmentRequest) -> TranslationItem:
        n = self.config.retrieval.query_translation.max_context_chars
        context = ""
        if n and request.context:
            start = request.context_mention_start
            if start is not None:
                context, _ = context_window(request.context, start, start + len(request.surface), n)
            else:
                context = request.context[:n]
        return TranslationItem(request.surface, request.entity_type, request.language, context)

    def _prefetch_translations(self, requests: list[AlignmentRequest]) -> None:
        """One batched translation for the mentions of a document that still need a decision. A failure
        here is not final: `align_one` asks again per mention and applies `on_failure` there."""
        translator = self.translator
        if translator is None:
            return
        with self._repo_lock:
            todo = [r for r in requests
                    if self._needs_translation(r) and self.repository.get_by_key(self.alignment_key(r)) is None]
        if not todo:
            return
        items = [self._translation_item(r) for r in todo]
        try:
            got = translator.translate(items)  # answers land in the cache
        except TranslationFailed:
            return  # provider/budget: align_one asks again per mention
        # Well-formed answers that left an item out (asked twice already): not asked a third time.
        self._unanswered.update(i for i in items if i not in got)

    def _translation_for(self, request: AlignmentRequest) -> list[str]:
        item = self._translation_item(request)
        if item in self._unanswered:
            raise TranslationFailed("QUERY_TRANSLATION_MISSING")
        got = self.translator.translate([item])  # type: ignore[union-attr]
        if item not in got:
            raise TranslationFailed("QUERY_TRANSLATION_MISSING")
        return got[item]

    def _result(
        self, key: str, request: AlignmentRequest, considered: list[Candidate], adj: Adjudication
    ) -> AlignmentResult:
        candidates = []
        for position, cand in enumerate(considered, start=1):
            judgement = adj.judgements.get(cand.target_uri)
            candidates.append(
                AlignmentCandidate(
                    target_uri=cand.target_uri,
                    retrieval_score=cand.fused_score,
                    semantic_relation=judgement.relation if judgement else "UNKNOWN",
                    method=cand.primary_method,
                    record_type=cand.info.record_type,
                    label=cand.info.label,
                    matched_surface=cand.best_match.entry.surface,
                    methods=cand.methods,
                    method_scores={m: round(s, 6) for m, s in sorted(cand.method_scores.items())},
                    retrieval_rank=position,
                    adjudication_certainty=judgement.certainty if judgement else None,
                )
            )
        methods = list(self.index.active_methods)
        if adj.extra_candidates or any(s.action == "SEARCH" for s in adj.steps):
            methods.append("agent_search")
        return AlignmentResult(
            alignment_run_id=alignment_run_id_from_key(key),
            mention_id=request.mention_id,
            mesh_snapshot_id=self.mesh.snapshot_id,
            kg_revision=self.kg.revision,
            mapping_type=adj.mapping_type,
            selected_target_uri=adj.selected_uri,
            candidates=candidates,
            requires_review=adj.requires_review,
            explanation=adj.explanation,
            retrieval_methods=methods,
            model_version=adj.model_version,
            prompt_version=adj.prompt_version,
            extraction_run_id=request.extraction_run_id,
            alignment_status=adj.status,
            adjudicator=adj.adjudicator,
            alignment_key=key,
            reason_codes=adj.reason_codes,
            uncertainty_notes=adj.uncertainty_notes,
        )

    # -------------------------------------------------------------- event

    def _publish(self, batch: AlignmentBatchResult, extraction_schema_version: str) -> AlignmentCompleted:
        run_ids = sorted(r.alignment_run_id for r in batch.results)
        event = AlignmentCompleted(
            event_id=event_id_for(ALIGNMENT_COMPLETED, stable_hash([batch.extraction_run_id, run_ids])),
            extraction_run_id=batch.extraction_run_id,
            document_version_id=batch.document_version_id,
            extraction_schema_version=extraction_schema_version,
            mesh_snapshot_id=self.mesh.snapshot_id,
            kg_revision=self.kg.revision,
            alignment_run_ids=run_ids,
            mention_count=len(batch.results),
            review_required_count=sum(r.requires_review for r in batch.results),
            nil_count=sum(r.mapping_type is MappingType.NIL for r in batch.results),
        )
        self.outbox.enqueue(event.event_type, batch.extraction_run_id, event.model_dump(mode="json"))
        return event
