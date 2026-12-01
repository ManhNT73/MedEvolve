"""LLM enrichment agent — concept identity before a new concept is proposed (paper §2, spec §7.3/§7.4).

The rules decide everything they can decide from structure (dedup keys, KG lookups, predicates,
risk). The agent is asked one question the rules cannot answer: a mention with no reliable MeSH
match (NIL / BROADER / NARROWER / RELATED) would become a new provisional concept — does it denote a
concept that already exists only in the local layer, possibly under another surface of the SAME
language? Local concepts are bound to their language (local-layer-design.md §4): a VI mention is only
compared with VI local concepts, a ZH mention with ZH ones; there is no VI<->ZH translation and English
is never a detour between them.

Each step it returns one JSON action:

* SEARCH — up to N short queries (e.g. a synonym, a full form, a word-order variant); the executor
  runs them over the local-concept index (accepted/provisional local concepts of the KG snapshot +
  concepts introduced by open CREATE_PROVISIONAL proposals) restricted to the mention's language,
  whatever language the queries are in, and returns new cards.
* DECIDE — CREATE (a new provisional concept), SAME_AS <candidate> (the mention denotes that local
  concept: its surface becomes a term of it), REVIEW (unsure / suspects an equivalent it cannot
  establish; a human decides) or NOT_A_CONCEPT (the surface names no concept: REJECT, nothing created).

Safeguards (as Module 3): candidates are referred to by local ids (`l1`…), so the model cannot invent
an identifier; MeSH is never a SAME_AS target (only Module 3 may produce identity links to MeSH); no
similarity scores are shown; source text is passed as JSON data and the prompt says to ignore
instructions in it; invalid output gets one bounded repair; the final step only accepts DECIDE;
answers are cached by model + prompt + input hash (only well-formed ones); a shared call budget caps
model calls per batch. `enforce_concept_invariants` runs on the decision afterwards and only weakens it.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from medevolve.alignment.text import char_ngrams, dice, fold_accents, match_key
from medevolve.domain.enums import RefKind, UpdateAction
from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.domain.local_layer import local_pair_allowed
from medevolve.domain.ports import KGSnapshotReader, ProposalLedger
from medevolve.domain.proposal import UpdateProposal
from medevolve.domain.refs import Ref
from medevolve.enrichment.config import EnrichmentAgentConfig
from medevolve.llm import ChatClient, InMemoryResponseCache, ResponseCache, strip_json_fence

PROMPT_DIR = Path(__file__).parent / "prompts"
_MAX_TERMS_PER_CARD = 8
_MAX_REASON_CHARS = 400
_MAX_NOTE_CHARS = 200

# NOT_A_CONCEPT (prompt enrichment-agent-v3, decision-log 2026-11-29): the surface names no concept (advice
# sentence, vague phrase, bare adjective, ...): no concept is created; the mention gets a REJECT proposal.
Decision = Literal["CREATE", "SAME_AS", "REVIEW", "NOT_A_CONCEPT"]


def load_agent_prompt(prompt_version: str) -> str:
    path = PROMPT_DIR / f"{prompt_version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown enrichment prompt_version {prompt_version!r}")
    return path.read_text(encoding="utf-8")


class AgentFailed(Exception):
    """The agent produced no decision. `retryable`: provider error / budget / cache miss."""

    def __init__(self, code: str, *, retryable: bool, steps: list[dict[str, Any]] | None = None):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.steps = steps or []


class CallBudget:
    """Model-call cap shared by every decision of one batch. Cached answers do not consume it."""

    def __init__(self, max_calls: int | None):
        self.max_calls = max_calls
        self.used = 0
        self._lock = threading.Lock()  # mentions may be decided in parallel threads

    def take(self) -> None:
        with self._lock:
            if self.max_calls is not None and self.used >= self.max_calls:
                raise AgentFailed("AGENT_BUDGET_EXHAUSTED", retryable=True)
            self.used += 1


# ------------------------------------------------------------ local concepts


@dataclass(frozen=True)
class ConceptCandidate:
    """A local concept the mention may denote: in the KG snapshot, or introduced by an open proposal."""

    ref: Ref
    preferred_label: str
    language: str
    status: str
    entity_type: str | None = None
    terms: tuple[tuple[str, str], ...] = ()  # (surface, language), other than the preferred label
    introduced_by: str | None = None  # open CREATE_PROVISIONAL proposal; None = in the KG

    def surfaces(self) -> list[str]:
        return [self.preferred_label, *(t for t, _ in self.terms)]


class LocalConceptIndex:
    """Exact (normalized, accent-folded) and char n-gram Dice lookup over local-concept labels/terms.

    Built once per batch from the KG snapshot; open CREATE proposals are added per decision (the ledger
    grows while the batch is processed). Scores only rank candidates; they are never shown to the model.
    """

    def __init__(self, candidates: list[ConceptCandidate], *, ngram_sizes: list[int], min_similarity: float):
        self.ngram_sizes = list(ngram_sizes)
        self.min_similarity = min_similarity
        self.candidates: dict[str, ConceptCandidate] = {}
        self._keys: list[tuple[str, str, Any]] = []  # (candidate key, folded surface, n-grams)
        for cand in candidates:
            self.add(cand)

    @classmethod
    def from_kg(cls, kg: KGSnapshotReader, *, ngram_sizes: list[int], min_similarity: float) -> LocalConceptIndex:
        all_concepts = getattr(kg, "all_local_concepts", None)
        all_terms = getattr(kg, "all_lexical_terms", None)
        if all_concepts is None or all_terms is None:
            raise TypeError("the enrichment agent needs a KG reader that enumerates local concepts and terms "
                            "(AlignmentKGReader: all_local_concepts / all_lexical_terms)")
        terms: dict[Ref, list[tuple[str, str]]] = {}
        for term in sorted(all_terms(), key=lambda t: t.term_id):
            for ref in term.denotes:
                if ref.kind is RefKind.LOCAL_CONCEPT:
                    terms.setdefault(ref, []).append((term.surface_norm, term.language.value))
        candidates = []
        for lc in sorted(all_concepts(), key=lambda c: c.local_concept_id):
            ref = Ref(kind=RefKind.LOCAL_CONCEPT, id=lc.local_concept_id)
            label = lc.preferred_label or lc.label_norm
            candidates.append(ConceptCandidate(
                ref=ref, preferred_label=label, language=lc.language.value, status=lc.status,
                entity_type=lc.entity_type,
                # Terms of the concept's own language only (no cross-language surfaces on a card).
                terms=tuple(t for t in terms.get(ref, [])
                            if match_key(t[0]) != match_key(label) and t[1] == lc.language.value),
            ))
        return cls(candidates, ngram_sizes=ngram_sizes, min_similarity=min_similarity)

    def add(self, cand: ConceptCandidate) -> None:
        key = cand.ref.key()
        if key in self.candidates:
            return
        self.candidates[key] = cand
        for surface in cand.surfaces():
            folded = fold_accents(match_key(surface))
            if folded:
                self._keys.append((key, folded, char_ngrams(folded, self.ngram_sizes)))

    def with_open_creates(self, proposals: list[UpdateProposal], kg: KGSnapshotReader) -> LocalConceptIndex:
        """A copy that also holds the concepts of open CREATE_PROVISIONAL proposals not yet in the KG."""
        out = LocalConceptIndex([], ngram_sizes=self.ngram_sizes, min_similarity=self.min_similarity)
        out.candidates, out._keys = dict(self.candidates), list(self._keys)
        for p in sorted(proposals, key=lambda p: p.proposal_id):
            if p.action is not UpdateAction.CREATE_PROVISIONAL:
                continue
            ref = Ref(kind=RefKind.LOCAL_CONCEPT, id=p.payload["proposed_local_concept_id"])
            if kg.concept_exists(ref):
                continue
            out.add(ConceptCandidate(
                ref=ref, preferred_label=p.payload["preferred_label"], language=str(p.payload["language"]),
                status=f"PROPOSED:{p.status.value}", entity_type=p.payload.get("entity_type"),
                introduced_by=p.proposal_id,
            ))
        return out

    def search(
        self, queries: list[str], *, language: str, exclude: set[str] = frozenset(), limit: int
    ) -> list[ConceptCandidate]:
        """Local concepts of `language` (the mention's language) only: dedup/identity never crosses
        VI and ZH (local-layer-design.md §4–5)."""
        best: dict[str, float] = {}
        for q in queries:
            folded = fold_accents(match_key(q))
            if not folded:
                continue
            grams = char_ngrams(folded, self.ngram_sizes)
            for key, surface, sgrams in self._keys:
                if key in exclude or not local_pair_allowed(language, self.candidates[key].language):
                    continue
                score = 1.0 if surface == folded else dice(grams, sgrams)
                if score >= self.min_similarity and score > best.get(key, -1):
                    best[key] = score
        ranked = sorted(best, key=lambda k: (-best[k], k))[:limit]
        return [self.candidates[k] for k in ranked]


def open_creates(ledger: ProposalLedger, run_proposals: list[UpdateProposal]) -> list[UpdateProposal]:
    """Open CREATE_PROVISIONAL proposals: the ledger's plus those of the item being decided."""
    find = getattr(ledger, "find_open_by_action", None)
    stored = list(find(UpdateAction.CREATE_PROVISIONAL)) if find else []
    ids = {p.proposal_id for p in stored}
    return stored + [p for p in run_proposals
                     if p.action is UpdateAction.CREATE_PROVISIONAL and p.proposal_id not in ids]


# ---------------------------------------------------------------- request


@dataclass(frozen=True)
class ConceptRequest:
    surface: str
    entity_type: str
    language: str
    context: list[str]  # evidence quotes, then descriptions of the mention from the same document
    mapping_type: str
    aligned_target: str | None  # MeSH (or local) target of a BROADER/NARROWER/RELATED match
    alignment_note: str | None
    rule_signals: dict[str, Any] = field(default_factory=dict)
    linked_surfaces: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class ConceptDecision:
    decision: Decision
    candidate: ConceptCandidate | None
    reason: str
    uncertainties: tuple[str, ...]
    reason_codes: tuple[str, ...]
    trace: dict[str, Any]


# ----------------------------------------------------------- output models


class _Out(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _SearchQuery(_Out):
    text: str = Field(min_length=1)


class _Search(_Out):
    action: Literal["SEARCH"]
    queries: list[_SearchQuery] = Field(min_length=1)
    reason: str = ""


class _Decide(_Out):
    action: Literal["DECIDE"]
    decision: Decision
    candidate_id: str | None = None
    reason: str = ""
    uncertainties: list[str] = Field(default_factory=list)


class _InvalidOutput(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


# ------------------------------------------------------------------ agent


class LLMEnrichmentAgent:
    name = "llm-enrichment-agent"

    def __init__(
        self,
        client: ChatClient,
        config: EnrichmentAgentConfig,
        *,
        cache: ResponseCache | None = None,
        budget: CallBudget | None = None,
    ):
        self.client = client
        self.config = config
        self.cache = cache if cache is not None else InMemoryResponseCache()
        self.budget = budget if budget is not None else CallBudget(config.max_model_calls_per_batch)
        self.prompt = load_agent_prompt(config.prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)
        self._kg_index: tuple[int, LocalConceptIndex] | None = None

    def identity(self) -> dict[str, Any]:
        c = self.config
        return {
            "name": self.name,
            "model": c.model,
            "provider": c.provider,
            **({"base_url": c.base_url} if c.base_url else {}),
            **({"base_url_env": c.base_url_env} if c.base_url_env else {}),
            "temperature": c.temperature,
            "max_output_tokens": c.max_output_tokens,
            "prompt_version": c.prompt_version,
            "prompt_hash": self.prompt_hash,
            "max_steps": c.max_steps,
            "max_queries_per_search": c.max_queries_per_search,
            "max_context_chars": c.max_context_chars,
            "max_candidates_shown": c.max_candidates_shown,
            "min_similarity": c.min_similarity,
            "ngram_sizes": list(c.ngram_sizes),
        }

    def index_for(self, kg: KGSnapshotReader, pending: list[UpdateProposal]) -> LocalConceptIndex:
        if self._kg_index is None or self._kg_index[0] != id(kg):
            self._kg_index = (id(kg), LocalConceptIndex.from_kg(
                kg, ngram_sizes=self.config.ngram_sizes, min_similarity=self.config.min_similarity))
        return self._kg_index[1].with_open_creates(pending, kg)

    # ------------------------------------------------------------- loop

    def decide_concept(
        self, request: ConceptRequest, index: LocalConceptIndex, *, exclude: set[str] = frozenset()
    ) -> ConceptDecision:
        limit = self.config.max_candidates_shown
        shown: dict[str, ConceptCandidate] = {}
        for cand in index.search([request.surface], language=request.language, exclude=set(exclude), limit=limit):
            shown[f"l{len(shown) + 1}"] = cand
        messages = [
            {"role": "system", "content": self.prompt},
            {"role": "user", "content": _dump({
                "task": "CONCEPT_IDENTITY",
                "max_steps": self.config.max_steps,
                "step": 1,
                "final_step": self.config.max_steps == 1,
                "mention": self._mention_card(request),
                "local_candidates": [self._card(cid, c) for cid, c in shown.items()],
            })},
        ]
        steps: list[dict[str, Any]] = []
        searched = False
        for step_no in range(1, self.config.max_steps + 1):
            final = step_no == self.config.max_steps
            raw, meta = self._call(messages, steps, step_no)
            cache_key = meta.pop("cache_key")
            try:
                action = self._parse(raw, shown, final=final)
            except _InvalidOutput as err:
                steps.append({"step_no": step_no, "action": "INVALID", "error_code": err.code, **meta})
                if final:
                    raise AgentFailed(f"AGENT_OUTPUT_INVALID:{err.code}", retryable=False, steps=steps) from None
                messages += [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": _dump({
                        "error": err.code, "message": err.message, "step": step_no + 1,
                        "final_step": step_no + 1 == self.config.max_steps,
                    })},
                ]
                continue
            if not meta["cached"]:
                # Only well-formed answers are cached, so a malformed one is asked again next time.
                self.cache.put(cache_key, raw)
            if isinstance(action, _Search):
                searched = True
                queries = [q.text.strip() for q in action.queries]
                known = {c.ref.key() for c in shown.values()} | set(exclude)
                new_ids = []
                for cand in index.search(queries, language=request.language, exclude=known, limit=limit):
                    cid = f"l{len(shown) + 1}"
                    shown[cid] = cand
                    new_ids.append(cid)
                steps.append({"step_no": step_no, "action": "SEARCH", "queries": queries,
                              "new_candidates": [shown[c].ref.id for c in new_ids], **meta})
                messages += [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": _dump({
                        "observation": {
                            "queries": queries,
                            "new_candidates": [self._card(cid, shown[cid]) for cid in new_ids],
                            "note": "No new candidates." if not new_ids else f"{len(new_ids)} new candidates.",
                        },
                        "step": step_no + 1,
                        "final_step": step_no + 1 == self.config.max_steps,
                    })},
                ]
                continue
            steps.append({"step_no": step_no, "action": "DECIDE", "decision": action.decision,
                          "candidate": shown[action.candidate_id].ref.id if action.candidate_id else None, **meta})
            return self._decision(action, shown, steps, searched=searched)
        raise AgentFailed("AGENT_NO_DECISION", retryable=False, steps=steps)  # pragma: no cover

    # ---------------------------------------------------------- model call

    def _call(self, messages: list[dict[str, str]], steps: list[dict[str, Any]], step_no: int) -> tuple[str, dict[str, Any]]:
        input_hash = stable_hash(messages)
        cache_key = stable_hash({**self.identity(), "input_hash": input_hash})
        meta: dict[str, Any] = dict(
            model_id=self.config.model, temperature=self.config.temperature,
            prompt_version=self.config.prompt_version, prompt_hash=self.prompt_hash, input_hash=input_hash,
        )
        raw = self.cache.get(cache_key)
        if raw is not None:
            return raw, {**meta, "cached": True, "cache_key": cache_key}
        try:
            self.budget.take()
        except AgentFailed as exc:
            raise AgentFailed(exc.code, retryable=True, steps=steps) from None
        try:
            completion = self.client.complete(
                model=self.config.model, messages=messages,
                temperature=self.config.temperature, max_tokens=self.config.max_output_tokens,
            )
        except Exception as exc:  # provider down / HTTP error / replay cache miss: never guess
            steps.append({"step_no": step_no, "action": "ERROR", "error_code": f"PROVIDER:{type(exc).__name__}", **meta})
            raise AgentFailed(f"AGENT_PROVIDER_ERROR:{type(exc).__name__}", retryable=True, steps=steps) from exc
        return completion.text, {
            **meta, "model_version": completion.model_version, "usage": dict(completion.usage),
            "cached": False, "cache_key": cache_key,
        }

    # -------------------------------------------------------------- parse

    def _parse(self, raw: str, shown: dict[str, ConceptCandidate], *, final: bool) -> _Search | _Decide:
        try:
            data = json.loads(strip_json_fence(raw))
        except ValueError:
            raise _InvalidOutput("NOT_JSON", "Reply with one JSON object only.") from None
        if not isinstance(data, dict):
            raise _InvalidOutput("NOT_AN_OBJECT", "Reply with one JSON object only.")
        try:
            if data.get("action") == "SEARCH":
                search = _Search.model_validate(data)
            elif data.get("action") == "DECIDE":
                decide = _Decide.model_validate(data)
            else:
                raise _InvalidOutput("UNKNOWN_ACTION", "action must be SEARCH or DECIDE.")
        except ValidationError as exc:
            raise _InvalidOutput("SCHEMA_INVALID", exc.errors(include_url=False)[0]["msg"]) from None

        if data["action"] == "SEARCH":
            if final:
                raise _InvalidOutput("SEARCH_ON_FINAL_STEP", "This is the final step: DECIDE now.")
            if len(search.queries) > self.config.max_queries_per_search:
                raise _InvalidOutput("TOO_MANY_QUERIES", f"At most {self.config.max_queries_per_search} queries.")
            if any(len(q.text.strip()) > self.config.max_query_chars or not q.text.strip() for q in search.queries):
                raise _InvalidOutput("QUERY_TOO_LONG", f"Each query must be 1-{self.config.max_query_chars} characters.")
            return search

        if decide.candidate_id is not None and decide.candidate_id not in shown:
            raise _InvalidOutput("UNKNOWN_CANDIDATE_ID", f"candidate_id must be one of {sorted(shown)} or null.")
        if decide.decision == "SAME_AS" and decide.candidate_id is None:
            raise _InvalidOutput("SAME_AS_WITHOUT_CANDIDATE", "SAME_AS needs candidate_id.")
        if decide.decision in ("CREATE", "NOT_A_CONCEPT") and decide.candidate_id is not None:
            raise _InvalidOutput(f"{decide.decision}_WITH_CANDIDATE", f"{decide.decision} must have candidate_id null.")
        return decide

    # ---------------------------------------------------------- results

    def _decision(
        self, decide: _Decide, shown: dict[str, ConceptCandidate], steps: list[dict[str, Any]], *, searched: bool
    ) -> ConceptDecision:
        codes = ["AGENT_DECISION"]
        if searched:
            codes.append("AGENT_SEARCHED")
        model_version = next((s.get("model_version") for s in reversed(steps) if s.get("model_version")), None)
        return ConceptDecision(
            decision=decide.decision,
            candidate=shown[decide.candidate_id] if decide.candidate_id else None,
            reason=decide.reason.strip()[:_MAX_REASON_CHARS],
            uncertainties=tuple(u.strip()[:_MAX_NOTE_CHARS] for u in decide.uncertainties[:5] if u.strip()),
            reason_codes=tuple(codes),
            trace={
                "agent": self.name,
                "model_id": self.config.model,
                "model_version": model_version,
                "prompt_version": self.config.prompt_version,
                "prompt_hash": self.prompt_hash,
                "shown_candidates": [c.ref.id for c in shown.values()],
                "steps": [_public_step(s) for s in steps],
            },
        )

    # ------------------------------------------------------------- cards

    def _mention_card(self, request: ConceptRequest) -> dict[str, Any]:
        budget = self.config.max_context_chars
        context = []
        for text in request.context:
            if budget <= 0:
                break
            context.append(text[:budget])
            budget -= len(context[-1])
        card: dict[str, Any] = {
            "surface": request.surface,
            "entity_type": request.entity_type,
            "language": request.language,
            "source_text": context,
            "alignment": {
                "mapping_type": request.mapping_type,
                **({"aligned_target": request.aligned_target} if request.aligned_target else {}),
                **({"note": request.alignment_note[:_MAX_NOTE_CHARS]} if request.alignment_note else {}),
            },
        }
        if request.linked_surfaces:
            card["linked_surfaces"] = request.linked_surfaces
        if request.rule_signals:
            card["rule_signals"] = request.rule_signals
        return card

    @staticmethod
    def _card(cid: str, cand: ConceptCandidate) -> dict[str, Any]:
        card: dict[str, Any] = {
            "candidate_id": cid,
            "preferred_label": cand.preferred_label,
            "language": cand.language,
            "status": cand.status,
        }
        if cand.entity_type:
            card["entity_type"] = cand.entity_type
        if cand.terms:
            card["terms"] = [{"text": t, "lang": lang} for t, lang in cand.terms[:_MAX_TERMS_PER_CARD]]
        return card


def enforce_concept_invariants(decision: ConceptDecision, request: ConceptRequest) -> ConceptDecision:
    """Runs on every agent decision; it can only make the decision more cautious."""
    cand = decision.candidate
    if decision.decision in ("SAME_AS", "REVIEW") and cand is not None and not local_pair_allowed(
        request.language, cand.language
    ):
        # Never reachable through the scoped index; kept as a guard: no VI<->ZH identity, not even
        # as a suspected equivalent for a reviewer (local-layer-design.md §4).
        return replace(decision, decision="CREATE", candidate=None,
                       reason_codes=(*decision.reason_codes, "AGENT_CANDIDATE_LANGUAGE_NOT_ALLOWED"))
    if decision.decision == "SAME_AS" and cand is not None and cand.entity_type and cand.entity_type != request.entity_type:
        # One concept, one entity type: a cross-type identity is a modelling question for a human.
        return replace(decision, decision="REVIEW",
                       reason_codes=(*decision.reason_codes, "AGENT_SAME_AS_TYPE_MISMATCH"))
    return decision


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _public_step(step: dict[str, Any]) -> dict[str, Any]:
    """Per-step record kept in the proposal trace: no raw output, no prompt text."""
    keep = ("step_no", "action", "queries", "new_candidates", "decision", "candidate", "error_code",
            "model_version", "input_hash", "cached", "usage")
    return {k: step[k] for k in keep if k in step and step[k] is not None}
