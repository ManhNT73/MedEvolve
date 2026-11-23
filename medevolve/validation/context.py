"""Collect everything the gates read for one proposal, once.

The same facts form the input fingerprint of the validation key, so a replay
with unchanged inputs returns the stored result (no second LLM call), and any
change that matters — a new KG revision, a superseded document version, a
duplicate accepted elsewhere — produces a new validation run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from medevolve.domain.enums import ProposalStatus, RefKind
from medevolve.domain.hashing import sha256_hex
from medevolve.domain.ports import (
    DocumentTextView,
    DocumentVersionView,
    ProposalStore,
    SourceView,
    UpstreamRecords,
)
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.schemas import (
    AlignmentResult,
    ClaimCandidate,
    DescriptionCandidate,
    EvidenceSpan,
    ExtractionResult,
    Mention,
)


@dataclass(frozen=True)
class ResolvedEvidence:
    evidence_id: str
    span: EvidenceSpan | None
    # Normalized text of the span's document version (Module 2 2.0 offsets are document-absolute).
    document: DocumentTextView | None
    # document.text[start:end] in code points, never re-normalized (handoff contract); None if out of range.
    quote: str | None

    @property
    def fingerprint(self) -> dict[str, Any]:
        return {
            "id": self.evidence_id,
            "span": [self.span.document_version_id, self.span.start_char, self.span.end_char, self.span.quote_hash]
            if self.span
            else None,
            "document_text_hash": self.document.text_hash if self.document else None,
            "quote_hash": sha256_hex(self.quote) if self.quote is not None else None,
        }


@dataclass(frozen=True)
class RelatedProposal:
    """Another ledger entry about the same change (same dedup key, or a NO_OP duplicate of it)."""

    proposal_id: str
    status: ProposalStatus
    document_version_id: str
    via: str  # "dedup_key" | "duplicate_of"


# Dependencies in these statuses will never introduce the concept they promised.
FAILED_DEPENDENCY_STATUSES: frozenset[ProposalStatus] = frozenset(
    {ProposalStatus.REJECTED, ProposalStatus.REJECTED_BY_HUMAN, ProposalStatus.MANUAL_RECOVERY}
)


@dataclass
class ValidationInputs:
    proposal: UpdateProposal
    extraction: ExtractionResult | None
    alignment: AlignmentResult | None
    evidence: dict[str, ResolvedEvidence]
    versions: dict[str, DocumentVersionView | None]
    sources: dict[str, SourceView | None]
    related: list[RelatedProposal] = field(default_factory=list)
    # Normalized text of every document version above (corroboration: near-duplicate detection).
    texts: dict[str, DocumentTextView | None] = field(default_factory=dict)
    # depends_on -> current status (None = not in the ledger).
    dependencies: dict[str, ProposalStatus | None] = field(default_factory=dict)

    @property
    def failed_dependencies(self) -> list[str]:
        return sorted(d for d, s in self.dependencies.items() if s is None or s in FAILED_DEPENDENCY_STATUSES)

    # ------------------------------------------------------------ lookups

    @property
    def mention(self) -> Mention | None:
        if self.extraction is None or self.proposal.subject_ref.kind is not RefKind.MENTION:
            return None
        return next((m for m in self.extraction.mentions if m.mention_id == self.proposal.subject_ref.id), None)

    @property
    def description(self) -> DescriptionCandidate | None:
        if self.extraction is None or self.proposal.subject_ref.kind is not RefKind.DESCRIPTION_CANDIDATE:
            return None
        sid = self.proposal.subject_ref.id
        return next((d for d in self.extraction.descriptions if d.description_candidate_id == sid), None)

    @property
    def claim(self) -> ClaimCandidate | None:
        if self.extraction is None or self.proposal.subject_ref.kind is not RefKind.CLAIM_CANDIDATE:
            return None
        return next((c for c in self.extraction.claims if c.claim_candidate_id == self.proposal.subject_ref.id), None)

    def mention_by_id(self, mention_id: str) -> Mention | None:
        if self.extraction is None:
            return None
        return next((m for m in self.extraction.mentions if m.mention_id == mention_id), None)

    def source_for_version(self, document_version_id: str) -> SourceView | None:
        version = self.versions.get(document_version_id)
        return self.sources.get(version.source_id) if version else None

    def fingerprint(self) -> dict[str, Any]:
        a = self.alignment
        return {
            "extraction": self.extraction.extraction_run_id if self.extraction else None,
            "alignment": [a.alignment_run_id, a.mapping_type.value, a.selected_target_uri, a.mesh_snapshot_id]
            if a
            else None,
            "evidence": [self.evidence[k].fingerprint for k in sorted(self.evidence)],
            "versions": {
                k: [v.status, v.superseded_by, v.source_id] if v else None for k, v in sorted(self.versions.items())
            },
            "sources": {
                k: [s.trust_tier, s.approved, s.enabled, s.allow_store, s.license_policy, s.source_cluster_id]
                if s
                else None
                for k, s in sorted(self.sources.items())
            },
            "related": sorted([r.proposal_id, r.status.value, r.document_version_id, r.via] for r in self.related),
            "texts": {k: t.text_hash if t else None for k, t in sorted(self.texts.items())},
            "dependencies": {k: s.value if s else None for k, s in sorted(self.dependencies.items())},
        }


def gather_inputs(proposal: UpdateProposal, upstream: UpstreamRecords, ledger: ProposalStore) -> ValidationInputs:
    extraction = upstream.get_extraction(proposal.extraction_run_id)
    alignment = upstream.get_alignment(proposal.alignment_run_id) if proposal.alignment_run_id else None
    spans = {s.evidence_id: s for s in extraction.evidence_spans} if extraction else {}

    evidence: dict[str, ResolvedEvidence] = {}
    for evidence_id in proposal.evidence_ids:
        span = spans.get(evidence_id)
        document = upstream.get_document_text(span.document_version_id) if span else None
        quote = None
        if span and document and span.end_char <= len(document.text):
            quote = document.text[span.start_char : span.end_char]
        evidence[evidence_id] = ResolvedEvidence(evidence_id, span, document, quote)

    related: list[RelatedProposal] = []
    if proposal.dedup_key:
        related += [
            RelatedProposal(p.proposal_id, p.status, p.document_version_id, "dedup_key")
            for p in ledger.find_by_dedup_key(proposal.dedup_key)
            if p.proposal_id != proposal.proposal_id
        ]
    related += [
        RelatedProposal(p.proposal_id, p.status, p.document_version_id, "duplicate_of")
        for p in ledger.find_duplicates_of(proposal.proposal_id)
    ]

    version_ids = {proposal.document_version_id, *(e.span.document_version_id for e in evidence.values() if e.span)}
    version_ids |= {r.document_version_id for r in related}
    versions = {v: upstream.get_document_version(v) for v in sorted(version_ids)}
    source_ids = {v.source_id for v in versions.values() if v}
    sources = {s: upstream.get_source(s) for s in sorted(source_ids)}
    texts = {v: upstream.get_document_text(v) for v in sorted(version_ids)}
    dependencies = {}
    for dep in proposal.depends_on:
        found = ledger.get(dep)
        dependencies[dep] = found.status if found else None

    return ValidationInputs(proposal, extraction, alignment, evidence, versions, sources, related, texts, dependencies)
