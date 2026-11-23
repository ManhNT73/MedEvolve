"""Test builders standing in for modules 1–3 outputs.

IDs like `mesh:PLACEHOLDER_*` are placeholders (spec convention), not real MeSH IDs.
Texts are fixture data, not verified medical statements.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any

from medevolve.domain.enums import MappingType
from medevolve.domain.ports import DocumentVersionView, SourceView
from medevolve.domain.schemas import AlignmentResult, ExtractionResult
from medevolve.enrichment import EnrichmentPolicyConfig, EnrichmentService
from medevolve.persistence.memory import (
    InMemoryAuditLog,
    InMemoryKGSnapshot,
    InMemoryOutbox,
    InMemoryProcessedEvents,
    InMemoryProposalLedger,
    InMemoryReviewRepository,
    InMemoryUpstreamStore,
    InMemoryValidationRepository,
)
from medevolve.validation import ReviewService, SemanticJudge, ValidationPolicyConfig, ValidationService

MESH_SNAPSHOT = "mesh-test-snapshot"
KG_REVISION = 45
DENGUE = "mesh:PLACEHOLDER_DENGUE"
FEVER = "mesh:PLACEHOLDER_FEVER"
VIRUS_DISEASES = "mesh:PLACEHOLDER_VIRUS_DISEASES"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


BASE_KG: dict[str, Any] = {
    "revision": KG_REVISION,
    "mesh_snapshot_id": MESH_SNAPSHOT,
    "mesh_records": [
        {"mesh_uri": DENGUE, "terms": [{"label": "Dengue", "lang": "en"}]},
        {"mesh_uri": FEVER, "terms": [{"label": "Fever", "lang": "en"}]},
        {"mesh_uri": VIRUS_DISEASES, "terms": [{"label": "Virus Diseases", "lang": "en"}]},
    ],
    "local_concepts": [],
    "lexical_terms": [],
    "descriptions": [],
    "claims": [],
}


def kg_snapshot(**sections: Any) -> InMemoryKGSnapshot:
    data = copy.deepcopy(BASE_KG)
    for key, value in sections.items():
        if key in ("revision", "mesh_snapshot_id"):
            data[key] = value
        else:
            data[key] = data.get(key, []) + list(value)
    return InMemoryKGSnapshot(data)


class ExtractionBuilder:
    def __init__(self, run_id: str = "ext_001", language: str = "vi", doc_version: str = "dv_001", chunk: str = "chunk_001"):
        self.run_id, self.language, self.doc_version, self.chunk = run_id, language, doc_version, chunk
        self.mentions: list[dict] = []
        self.descriptions: list[dict] = []
        self.claims: list[dict] = []
        self.spans: list[dict] = []
        self._texts: list[str] = []
        self._offset = 0

    def chunk_text(self) -> str:
        """The chunk's normalized text: evidence texts joined by one space (offsets are code points)."""
        return " ".join(self._texts)

    def evidence(self, evidence_id: str, text: str, stance: str = "SUPPORTS") -> str:
        start = self._offset
        self._offset += len(text) + 1
        self._texts.append(text)
        self.spans.append(
            {
                "evidence_id": evidence_id,
                "chunk_id": self.chunk,
                "start_char": start,
                "end_char": start + len(text),
                "text_hash": sha(text),
                "stance": stance,
            }
        )
        return evidence_id

    def mention(
        self,
        mention_id: str,
        surface: str,
        entity_type: str = "DISEASE_OR_SYNDROME",
        *,
        context: str | None = None,
        **extra: Any,
    ) -> str:
        text = context if context is not None else f"context for {surface}"
        ev = self.evidence(f"ev_{mention_id}", text)
        start = self.spans[-1]["start_char"] + text.index(surface)
        self.mentions.append(
            {
                "mention_id": mention_id,
                "surface": surface,
                "entity_type": entity_type,
                "start_char": start,
                "end_char": start + len(surface),
                "evidence_id": ev,
                **extra,
            }
        )
        return mention_id

    def description(self, desc_id: str, mention_id: str, text: str, evidence_ids: list[str] | None = None) -> str:
        if evidence_ids is None:
            evidence_ids = [self.evidence(f"ev_{desc_id}", text)]
        self.descriptions.append(
            {
                "description_candidate_id": desc_id,
                "subject_mention_id": mention_id,
                "text": text,
                "language": self.language,
                "evidence_ids": evidence_ids,
            }
        )
        return desc_id

    def claim(
        self,
        claim_id: str,
        subject: str,
        predicate: str,
        obj: str,
        *,
        polarity: str = "POSITIVE",
        qualifiers: dict | None = None,
        evidence_ids: list[str] | None = None,
        **extra: Any,
    ) -> str:
        if evidence_ids is None:
            text = extra.pop("evidence_text", None) or f"{subject} {predicate} {obj}"
            evidence_ids = [self.evidence(f"ev_{claim_id}", text)]
        self.claims.append(
            {
                "claim_candidate_id": claim_id,
                "subject_mention_id": subject,
                "predicate": predicate,
                "object_mention_id": obj,
                "polarity": polarity,
                "qualifiers": qualifiers or {},
                "evidence_ids": evidence_ids,
                **extra,
            }
        )
        return claim_id

    def build(self) -> ExtractionResult:
        return ExtractionResult.model_validate(
            {
                "schema_version": "1.0",
                "extraction_run_id": self.run_id,
                "document_version_id": self.doc_version,
                "chunk_id": self.chunk,
                "language": self.language,
                "mentions": self.mentions,
                "descriptions": self.descriptions,
                "claims": self.claims,
                "evidence_spans": self.spans,
                "model_metadata": {"model_id": "stub", "prompt_version": "extraction-v1", "schema_version": "1.0"},
            }
        )


def alignment(
    mention_id: str,
    mapping_type: MappingType | str,
    target: str | None = None,
    *,
    candidates: list[dict] | None = None,
    score: float = 0.9,
    requires_review: bool = False,
    kg_revision: int = KG_REVISION,
    mesh_snapshot_id: str = MESH_SNAPSHOT,
    run_id: str | None = None,
) -> AlignmentResult:
    mapping_type = MappingType(mapping_type)
    if candidates is None:
        candidates = []
        if target is not None:
            relation = mapping_type.value if mapping_type.value in {"EXACT", "SYNONYM", "BROADER", "NARROWER", "RELATED"} else "UNKNOWN"
            candidates.append({"target_uri": target, "retrieval_score": score, "semantic_relation": relation, "method": "hybrid"})
    return AlignmentResult.model_validate(
        {
            "schema_version": "1.0",
            "alignment_run_id": run_id or f"align_{mention_id}",
            "mention_id": mention_id,
            "mesh_snapshot_id": mesh_snapshot_id,
            "kg_revision": kg_revision,
            "mapping_type": mapping_type,
            "selected_target_uri": target if mapping_type is not MappingType.NIL else None,
            "candidates": candidates,
            "requires_review": requires_review,
            "explanation": "fixture",
            "retrieval_methods": ["exact_alias", "lexical", "embedding"],
        }
    )


class Harness:
    """Service + in-memory ledger/outbox; `kg` can be swapped to simulate new revisions."""

    def __init__(self, kg: InMemoryKGSnapshot | None = None, config: EnrichmentPolicyConfig | None = None):
        self.ledger = InMemoryProposalLedger()
        self.outbox = InMemoryOutbox()
        self.config = config
        self.kg = kg or kg_snapshot()

    def service(self) -> EnrichmentService:
        return EnrichmentService(self.kg, self.ledger, self.outbox, config=self.config)

    def run(self, extraction: ExtractionResult, alignments: list[AlignmentResult]):
        return self.service().propose(extraction, alignments)


def by_action(result, action) -> list:
    return [p for p in result.proposals if p.action == action]


def one(result, action):
    found = by_action(result, action)
    assert len(found) == 1, f"expected one {action}, got {[p.action for p in result.proposals]}"
    return found[0]


# ------------------------------------------------------------------ Module 5

TRUSTED_TIER = "TIER_TEST_TRUSTED"
SOURCE_ID = "src_test"


def auto_accept_config(**overrides: Any) -> ValidationPolicyConfig:
    """Auto-accept on and the fixture source trusted: isolates the gate under test."""
    return ValidationPolicyConfig(enable_auto_accept=True, auto_accept_trust_tiers=[TRUSTED_TIER], **overrides)


def make_source(**overrides: Any) -> SourceView:
    fields = dict(
        source_id=SOURCE_ID,
        trust_tier=TRUSTED_TIER,
        approved=True,
        enabled=True,
        allow_store=True,
        license_policy="CC-BY-4.0 (fixture)",
        source_cluster_id="cluster_test",
    )
    fields.update(overrides)
    return SourceView(**fields)


class Pipeline:
    """Module 4 + Module 5 over shared in-memory stores, standing in for modules 1–3 upstream."""

    def __init__(
        self,
        kg: InMemoryKGSnapshot | None = None,
        *,
        validation_config: ValidationPolicyConfig | None = None,
        enrichment_config: EnrichmentPolicyConfig | None = None,
        judge: SemanticJudge | None = None,
        source: SourceView | None = None,
    ):
        self.kg = kg or kg_snapshot()
        self.ledger = InMemoryProposalLedger()
        self.outbox = InMemoryOutbox()
        self.upstream = InMemoryUpstreamStore()
        self.validations = InMemoryValidationRepository()
        self.reviews = InMemoryReviewRepository()
        self.audit = InMemoryAuditLog()
        self.processed = InMemoryProcessedEvents()
        self.validation_config = validation_config or auto_accept_config()
        self.enrichment_config = enrichment_config
        self.judge = judge
        self.upstream.add_source(source or make_source())

    def register(self, builder: ExtractionBuilder, extraction: ExtractionResult, alignments: list[AlignmentResult],
                 *, source_id: str = SOURCE_ID) -> None:
        """What modules 1–3 would have persisted for this chunk."""
        self.upstream.add_extraction(extraction)
        for a in alignments:
            self.upstream.add_alignment(a)
        self.upstream.add_chunk(extraction.chunk_id, extraction.document_version_id, builder.chunk_text())
        if self.upstream.get_document_version(extraction.document_version_id) is None:
            self.upstream.add_document_version(
                DocumentVersionView(
                    document_version_id=extraction.document_version_id,
                    document_id=f"doc_{extraction.document_version_id}",
                    source_id=source_id,
                    language=extraction.language.value,
                    status="CURRENT",
                )
            )

    def enrich(self, builder: ExtractionBuilder, alignments: list[AlignmentResult], **kw: Any):
        extraction = builder.build()
        self.register(builder, extraction, alignments, **kw)
        service = EnrichmentService(self.kg, self.ledger, self.outbox, config=self.enrichment_config)
        return service.propose(extraction, alignments)

    def validator(self, kg: InMemoryKGSnapshot | None = None, **kw: Any) -> ValidationService:
        return ValidationService(
            kg=kg or self.kg,
            ledger=self.ledger,
            upstream=self.upstream,
            validations=self.validations,
            reviews=self.reviews,
            audit=self.audit,
            outbox=self.outbox,
            processed=self.processed,
            config=kw.pop("config", self.validation_config),
            judge=kw.pop("judge", self.judge),
            **kw,
        )

    def reviewer(self) -> ReviewService:
        return ReviewService(
            ledger=self.ledger, validations=self.validations, reviews=self.reviews, audit=self.audit, outbox=self.outbox
        )

    def validate_all(self, **kw: Any):
        return self.validator(**kw).validate_ready()

    def events(self, event_type: str) -> list[dict]:
        return [e["payload"] for e in self.outbox.events if e["event_type"] == event_type]

    def status_of(self, proposal_id: str):
        return self.ledger.get(proposal_id).status


def tamper(pipeline: Pipeline, proposal, **updates: Any):
    """Overwrite a stored proposal WITHOUT contract validation (simulates a corrupted/forged row)."""
    payload_updates = updates.pop("payload", None)
    if payload_updates is not None:
        updates["payload"] = {**proposal.payload, **payload_updates}
    forged = proposal.model_copy(update=updates)
    pipeline.ledger._by_idem[proposal.idempotency_key] = forged
    return forged


class FakeChat:
    """Stands in for the judge LLM. `reply` maps the request messages to the raw model text."""

    def __init__(self, reply, model_version: str = "judge-model-2026-01"):
        self.reply = reply
        self.model_version = model_version
        self.calls: list[list[dict]] = []

    def complete(self, *, model, messages, temperature, max_tokens):
        from medevolve.validation.judge import ChatCompletion

        self.calls.append(messages)
        text = self.reply(messages) if callable(self.reply) else self.reply
        return ChatCompletion(text=text, model_version=self.model_version)


def judge_reply(verdict: str = "SUPPORTS", cite: str | None = None, **extra: Any):
    """A well-formed judge answer citing the first evidence span of the request (or `cite`)."""
    import json as _json

    def reply(messages):
        evidence = _json.loads(messages[-1]["content"])["evidence"]
        ids = [cite or evidence[0]["evidence_span_id"]] if verdict != "INSUFFICIENT" else []
        return _json.dumps({"verdict": verdict, "evidence_span_ids": ids, "qualifiers_complete": True,
                            "missing_conditions": [], "note": "", **extra})

    return reply


# ------------------------------------------------------------------ Module 3

ALIGNMENT_FIXTURES = __import__("pathlib").Path(__file__).resolve().parent / "fixtures" / "alignment"


def alignment_mesh(mesh_snapshot_id: str | None = None):
    """The Module 3 fixture MeSH snapshot (placeholder IDs), optionally re-pinned to another id."""
    import json as _json

    from medevolve.mesh import mesh_snapshot_from_data

    data = _json.loads((ALIGNMENT_FIXTURES / "mesh_snapshot.json").read_text(encoding="utf-8"))
    if mesh_snapshot_id is not None:
        data["mesh_snapshot_id"] = mesh_snapshot_id
    return mesh_snapshot_from_data(data, source_name="mesh_snapshot.json")


def alignment_kg(mesh=None, *, revision: int = KG_REVISION, lexical_terms=(), local_concepts=()) -> InMemoryKGSnapshot:
    """KG snapshot whose MeSH projection is the given snapshot (all terms), plus local layer items."""
    from medevolve.mesh import kg_mesh_records

    mesh = mesh or alignment_mesh()
    return InMemoryKGSnapshot(
        {
            "revision": revision,
            "mesh_snapshot_id": mesh.snapshot_id,
            "mesh_records": kg_mesh_records(mesh),
            "lexical_terms": list(lexical_terms),
            "local_concepts": list(local_concepts),
        }
    )


VI_DENGUE_ALIAS = {"term_id": "lt_sxh", "surface": "sốt xuất huyết", "lang": "vi", "term_type": "SYNONYM",
                   "denotes": ["mesh:PLACEHOLDER_DENGUE"], "evidence_ids": ["ev_old_001"]}


def align_request(surface: str, entity_type: str = "DISEASE_OR_SYNDROME", language: str = "vi", **extra: Any):
    from medevolve.alignment import AlignmentRequest

    fields: dict[str, Any] = dict(
        extraction_run_id="ext_align", extraction_schema_version="1.0", document_version_id="dv_align",
        mention_id=extra.pop("mention_id", "m1"), surface=surface, entity_type=entity_type, language=language,
    )
    fields.update(extra)
    return AlignmentRequest(**fields)


class AlignmentHarness:
    """Module 3 service over in-memory stores; `config`/`kg` can be swapped between runs."""

    def __init__(self, *, mesh=None, kg=None, config=None, **service_kw: Any):
        from medevolve.persistence.memory import InMemoryAlignmentRepository

        self.mesh = mesh or alignment_mesh()
        self.kg = kg or alignment_kg(self.mesh)
        self.config = config
        self.repository = InMemoryAlignmentRepository()
        self.outbox = InMemoryOutbox()
        self.service_kw = service_kw

    def service(self, **kw: Any):
        from medevolve.alignment import AlignmentService

        return AlignmentService(self.mesh, self.kg, self.repository, self.outbox, config=kw.pop("config", self.config),
                                **{**self.service_kw, **kw})

    def align(self, surface: str, entity_type: str = "DISEASE_OR_SYNDROME", language: str = "vi", **kw: Any):
        record, _ = self.service().align_one(align_request(surface, entity_type, language, **kw))
        return record.result

    def events(self, event_type: str = "alignment.completed") -> list[dict]:
        return [e["payload"] for e in self.outbox.events if e["event_type"] == event_type]


class ScriptedChat:
    """Stands in for the alignment-agent LLM: returns scripted replies in order (str, dict, callable or Exception)."""

    def __init__(self, *replies: Any, model_version: str = "agent-model-2026-01"):
        self.replies = list(replies)
        self.model_version = model_version
        self.calls: list[list[dict]] = []

    def complete(self, *, model, messages, temperature, max_tokens):
        import json as _json

        from medevolve.llm import ChatCompletion

        self.calls.append([dict(m) for m in messages])
        if not self.replies:
            raise AssertionError("ScriptedChat ran out of replies")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = reply(messages)
        if isinstance(reply, dict):
            reply = _json.dumps(reply, ensure_ascii=False)
        return ChatCompletion(text=reply, model_version=self.model_version, usage={"prompt_tokens": 100, "completion_tokens": 20})


def agent_config(**agent_overrides: Any):
    """Alignment policy with the LLM agent adjudicator (scripted client in tests)."""
    from medevolve.alignment import AlignmentPolicyConfig

    on_failure = agent_overrides.pop("on_failure", "FAIL")
    data = AlignmentPolicyConfig().model_dump(mode="json")
    data["adjudication"].update(kind="llm_agent", on_failure=on_failure)
    data["adjudication"]["agent"].update({"model": "test/agent-model", **agent_overrides})
    return AlignmentPolicyConfig.model_validate(data)


def candidate_id(messages: list[dict], target_label: str) -> str:
    """The local id (`cN`) the agent was shown for the candidate with this preferred label."""
    import json as _json

    for message in messages:
        if message["role"] != "user":
            continue
        payload = _json.loads(message["content"])
        cards = payload.get("candidates") or payload.get("observation", {}).get("new_candidates", [])
        for card in cards:
            if card["preferred_label"] == target_label:
                return card["candidate_id"]
    raise AssertionError(f"no candidate labelled {target_label!r} was shown")
