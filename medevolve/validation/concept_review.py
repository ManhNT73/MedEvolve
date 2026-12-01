"""Concept check — the reviewer of unattended runs (decision-log 2026-11-29).

Module 5 sends to a reviewer every proposal it may not auto-accept: always a CREATE_PROVISIONAL, and every
change flagged upstream (e.g. an EXACT/SYNONYM resting on the model only). Runs without people used
`approve_all`, which approved them unread: in the 2026-11-28 VietMedKG run ~1/4 of the 402 new concepts
were not concept names, and ~2/5 of the BROADER relations pointed the wrong way. `ConceptCheckReviewer` is a
review policy (`orchestration.ReviewPolicy`) that asks a model about three kinds of pending change:

* NEW_CONCEPT (CREATE_PROVISIONAL): does the label name a medical concept?   CONCEPT -> approve
* ALIAS (ENRICH_LEXICAL / LINK): is the surface a name of exactly the target? SAME -> approve
* RELATION (LINK_RELATION): does "source BROADER/NARROWER/RELATED target" hold as written? CORRECT -> approve

Any other verdict (NOT_A_CONCEPT, NOT_SAME, WRONG_DIRECTION, WRONG) rejects the proposal (REJECTED_BY_HUMAN
in the audit trail, with this policy's reviewer id and reason; a wrong-direction relation is dropped, not
flipped). UNSURE, an answer missing for the item, a provider error, the request cap or a replay cache miss
-> no decision: the task stays open and nothing is written (never a guess). An item whose labels cannot
be resolved is left open too. Every other pre-apply task (claims, descriptions, ...) is approved as
`approve_all` does; this check is about names and concept relations, not a clinical judgement.

`prepare` asks for all open tasks of a review round in batches; verdicts are cached per item (model +
prompt + item), so a replay makes no call.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from medevolve.alignment.inputs import context_window
from medevolve.domain.enums import RefKind, ReviewDecision, UpdateAction
from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.domain.refs import Ref
from medevolve.llm import ChatClient, ResponseCache, strip_json_fence

PROMPT_DIR = Path(__file__).parent / "prompts"
PROMPT_VERSION = "concept-check-v1"
APPROVE_VERDICT = {"NEW_CONCEPT": "CONCEPT", "ALIAS": "SAME", "RELATION": "CORRECT"}
VERDICTS = {
    "NEW_CONCEPT": ("CONCEPT", "NOT_A_CONCEPT", "UNSURE"),
    "ALIAS": ("SAME", "NOT_SAME", "UNSURE"),
    "RELATION": ("CORRECT", "WRONG_DIRECTION", "WRONG", "UNSURE"),
}
_KIND_OF = {
    UpdateAction.CREATE_PROVISIONAL: "NEW_CONCEPT",
    UpdateAction.ENRICH_LEXICAL: "ALIAS",
    UpdateAction.LINK: "ALIAS",
    UpdateAction.LINK_RELATION: "RELATION",
}
_MAX_REASON_CHARS = 300

LabelOf = Callable[[Ref], "str | None"]


@dataclass(frozen=True)
class _Item:
    kind: str
    fields: tuple[tuple[str, str], ...]

    def card(self, item_id: str) -> dict[str, Any]:
        return {"id": item_id, "kind": self.kind, **{k: v for k, v in self.fields if v}}


def label_resolver(graph: Any, mesh: Any, ledger: Any) -> LabelOf:
    """Labels for the review items: MeSH records from the snapshot, local concepts from the graph, and
    concepts still introduced by an open CREATE_PROVISIONAL from the ledger."""
    from medevolve.domain.evolution import NodeKey, NodeLabel

    def label_of(ref: Ref) -> str | None:
        if ref.kind is RefKind.MESH_RECORD:
            record = mesh.get(ref.id) if mesh is not None else None
            return record.preferred_label if record is not None else None
        if ref.kind is not RefKind.LOCAL_CONCEPT:
            return None
        props = graph.state.node(NodeKey(label=NodeLabel.LOCAL_CONCEPT, id=ref.id))
        if props:
            return props.get("preferred_label")
        for p in ledger.find_open_by_action(UpdateAction.CREATE_PROVISIONAL):
            if p.payload.get("proposed_local_concept_id") == ref.id:
                return p.payload.get("preferred_label")
        return None

    return label_of


class ConceptCheckReviewer:
    name = "concept-check-reviewer"

    def __init__(self, client: ChatClient, agent: Any, *, cache: ResponseCache, upstream: Any = None,
                 label_of: LabelOf | None = None, batch_size: int = 20, context_chars: int = 240):
        """`agent`: model settings (model, provider, base_url[_env], temperature, max_output_tokens), e.g. the
        Module 4 agent config. `upstream`: `UpstreamRecords` for the source text around a new concept.
        `label_of`: concept labels for ALIAS/RELATION items (`label_resolver`); without it those tasks
        stay open."""
        self.client, self.agent, self.cache, self.upstream, self.label_of = client, agent, cache, upstream, label_of
        self.batch_size, self.context_chars = batch_size, context_chars
        self.prompt = (PROMPT_DIR / f"{PROMPT_VERSION}.txt").read_text(encoding="utf-8")
        self.prompt_hash = sha256_hex(self.prompt)
        self.stats: dict[str, int] = {"approved": 0, "rejected": 0, "undecided": 0, "other_approved": 0, "failures": 0}
        self.by_kind: dict[str, dict[str, int]] = {}

    def identity(self) -> dict[str, Any]:
        a = self.agent
        return {"name": self.name, "model": a.model, "provider": getattr(a, "provider", None),
                **({"base_url": a.base_url} if getattr(a, "base_url", None) else {}),
                **({"base_url_env": a.base_url_env} if getattr(a, "base_url_env", None) else {}),
                "temperature": a.temperature, "prompt_version": PROMPT_VERSION, "prompt_hash": self.prompt_hash}

    # ------------------------------------------------------------- policy

    def prepare(self, pending: list[tuple[Any, Any]]) -> None:
        """Called by `CycleRunner.review` with the open (task, proposal) pairs of a review round: one batched
        check for all of them (answers land in the cache)."""
        items = [i for _, p in pending if p is not None and (i := self._item(p)) is not None]
        self._verdicts(items)

    def __call__(self, task: Any, proposal: Any) -> tuple[ReviewDecision, str] | None:
        kind = _KIND_OF.get(proposal.action)
        if kind is None:
            self.stats["other_approved"] += 1
            return ReviewDecision.APPROVE, "concept-check review policy: not a name/relation change, approved (not a clinical judgement)"
        item = self._item(proposal)
        verdict = self._verdicts([item]).get(item) if item is not None else None
        counts = self.by_kind.setdefault(kind, {})
        if verdict is None or verdict[0] == "UNSURE":
            self.stats["undecided"] += 1
            counts["UNSURE" if verdict else "NO_ANSWER"] = counts.get("UNSURE" if verdict else "NO_ANSWER", 0) + 1
            return None
        counts[verdict[0]] = counts.get(verdict[0], 0) + 1
        text = f"concept check ({self.agent.model}), {kind}: {verdict[0]}. {verdict[1]}".strip()
        if verdict[0] == APPROVE_VERDICT[kind]:
            self.stats["approved"] += 1
            return ReviewDecision.APPROVE, text
        self.stats["rejected"] += 1
        return ReviewDecision.REJECT, text

    # ------------------------------------------------------------ internals

    def _item(self, proposal: Any) -> _Item | None:
        kind = _KIND_OF.get(proposal.action)
        p = proposal.payload
        if kind == "NEW_CONCEPT":
            return _Item(kind, (("label", str(p["preferred_label"])), ("entity_type", str(p.get("entity_type") or "")),
                                ("language", str(p["language"])), ("source_text", self._context(proposal))))
        if self.label_of is None or proposal.target_ref is None:
            return None
        target = self.label_of(proposal.target_ref)
        if not target:
            return None
        if kind == "ALIAS":
            return _Item(kind, (("surface", str(p["surface"])), ("language", str(p["language"])), ("target_label", target)))
        if kind == "RELATION":
            source = self.label_of(Ref.model_validate(p["source_ref"]))
            if not source:
                return None
            return _Item(kind, (("source_label", source), ("relation", str(p["relation"])), ("target_label", target)))
        return None

    def _context(self, proposal: Any) -> str:
        if self.upstream is None or not self.context_chars:
            return ""
        extraction = self.upstream.get_extraction(proposal.extraction_run_id)
        text = self.upstream.get_document_text(proposal.document_version_id)
        if extraction is None or text is None:
            return ""
        spans = {e.evidence_id: e for e in extraction.evidence_spans}
        for evidence_id in proposal.evidence_ids:
            span = spans.get(evidence_id)
            if span is not None:
                window, _ = context_window(text.text, span.start_char, span.end_char, self.context_chars)
                return window
        return ""

    def _key(self, item: _Item) -> str:
        return stable_hash({**self.identity(), "item": item.card("")})

    def _verdicts(self, items: list[_Item]) -> dict[_Item, tuple[str, str]]:
        out: dict[_Item, tuple[str, str]] = {}
        todo = []
        for item in dict.fromkeys(items):
            raw = self.cache.get(self._key(item))
            if raw is not None:
                verdict = json.loads(raw)
                out[item] = (verdict["verdict"], verdict["reason"])
            else:
                todo.append(item)
        for start in range(0, len(todo), self.batch_size):
            batch = todo[start:start + self.batch_size]
            for item, verdict in self._ask(batch).items():
                if verdict[0] != "UNSURE":  # an UNSURE item is asked again in a later round
                    self.cache.put(self._key(item), json.dumps({"verdict": verdict[0], "reason": verdict[1]}, ensure_ascii=False))
                out[item] = verdict
        return out

    def _ask(self, batch: list[_Item]) -> dict[_Item, tuple[str, str]]:
        ids = {f"k{n}": item for n, item in enumerate(batch, start=1)}
        messages = [
            {"role": "system", "content": self.prompt},
            {"role": "user", "content": json.dumps({"task": "CHECK_PROPOSED_CHANGES", "items": [i.card(k) for k, i in ids.items()]},
                                                   ensure_ascii=False, sort_keys=True)},
        ]
        try:
            completion = self.client.complete(model=str(self.agent.model), messages=messages,
                                              temperature=self.agent.temperature, max_tokens=self.agent.max_output_tokens)
        except Exception:  # provider down / request cap / replay cache miss: no decision, the tasks stay open
            self.stats["failures"] += 1
            return {}
        try:
            data = json.loads(strip_json_fence(completion.text))
        except ValueError:
            self.stats["failures"] += 1
            return {}
        out: dict[_Item, tuple[str, str]] = {}
        for entry in data.get("verdicts", []) if isinstance(data, dict) else []:
            item = ids.get(entry.get("id")) if isinstance(entry, dict) else None
            if item is not None and entry.get("verdict") in VERDICTS[item.kind]:
                out[item] = (entry["verdict"], str(entry.get("reason", "")).strip()[:_MAX_REASON_CHARS])
        return out
