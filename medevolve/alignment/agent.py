"""LLM alignment agent — semantic adjudication with a bounded, validated tool loop (§6.2 stage 2).

The model sees the mention in context and candidate cards (labels, terms, hierarchy, scope note,
which retrieval method found them — but no retrieval scores, so similarity cannot pass for
identity). Each step it returns one JSON action:

* SEARCH — up to N short queries; the executor runs them through the same `CandidateIndex`
  (exact/lexical/embedding, never the web) and returns new candidate cards as an observation.
* DECIDE — mapping_type, selected candidate and a relation per shown candidate.

Safeguards: candidates are referred to by local ids (`c1`…), so the model cannot invent a URI;
invalid output gets one bounded repair; the final step only accepts DECIDE; source text is
passed as JSON data and the prompt says to ignore instructions in it; every step records model,
returned version, temperature, prompt hash, input hash and raw/parsed output (no hidden
reasoning); answers are cached by model + prompt + input hash and only well-formed ones are
cached; a shared call budget caps model calls per batch. `enforce_invariants` still runs on the
verdict afterwards.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from medevolve.alignment.adjudication import (
    Adjudication,
    AdjudicationFailed,
    Judgement,
    surface_matches,
)
from medevolve.alignment.config import AlignmentPolicyConfig
from medevolve.alignment.inputs import AlignmentRequest
from medevolve.alignment.records import AgentStep
from medevolve.alignment.retrieval import Candidate, CandidateIndex, EntryRole, Query
from medevolve.alignment.translation import QueryTranslator
from medevolve.domain.enums import (
    RESOLVABLE_MAPPING_TYPES,
    AdjudicationCertainty,
    AlignmentStatus,
    CandidateRelation,
    MappingType,
)
from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.llm import ChatClient, InMemoryResponseCache, ResponseCache, strip_json_fence

PROMPT_DIR = Path(__file__).parent / "prompts"
_MAX_TERMS_PER_CARD = 8
_MAX_SUBORDINATE_PER_CARD = 5
_MAX_REASON_CHARS = 400
_MAX_NOTE_CHARS = 200

_RECORD_KIND = {
    "DESCRIPTOR": "MeSH descriptor",
    "SCR": "MeSH supplementary concept record",
    "LOCAL_CONCEPT": "MedEvolve local concept",
}


def load_agent_prompt(prompt_version: str) -> str:
    path = PROMPT_DIR / f"{prompt_version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown alignment prompt_version {prompt_version!r}")
    return path.read_text(encoding="utf-8")


class CallBudget:
    """Model-call cap shared by every mention of one batch. Cached answers do not consume it."""

    def __init__(self, max_calls: int | None):
        self.max_calls = max_calls
        self.used = 0
        self._lock = threading.Lock()  # mentions may be decided in parallel threads

    def take(self) -> None:
        with self._lock:
            if self.max_calls is not None and self.used >= self.max_calls:
                raise AdjudicationFailed("AGENT_BUDGET_EXHAUSTED", retryable=True)
            self.used += 1


# ----------------------------------------------------------- output models


class _Out(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _SearchQuery(_Out):
    text: str = Field(min_length=1)
    language: str = Field(default="en", min_length=2, max_length=8)


class _Search(_Out):
    action: Literal["SEARCH"]
    queries: list[_SearchQuery] = Field(min_length=1)
    reason: str = ""


class _Judgement(_Out):
    candidate_id: str
    relation: CandidateRelation
    certainty: AdjudicationCertainty | None = None


class _Decide(_Out):
    action: Literal["DECIDE"]
    mapping_type: MappingType
    selected_candidate_id: str | None = None
    judgements: list[_Judgement] = Field(default_factory=list)
    reason: str = ""
    uncertainties: list[str] = Field(default_factory=list)


class _InvalidOutput(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


# ------------------------------------------------------------------ agent


class LLMAlignmentAgent:
    name = "llm-alignment-agent"

    def __init__(
        self,
        client: ChatClient,
        config: AlignmentPolicyConfig,
        *,
        cache: ResponseCache | None = None,
        budget: CallBudget | None = None,
    ):
        agent = config.adjudication.agent
        if not agent.model:
            raise ValueError("the alignment agent needs adjudication.agent.model")
        self.client = client
        self.config = config
        self.agent = agent
        self.cache = cache if cache is not None else InMemoryResponseCache()
        self.budget = budget if budget is not None else CallBudget(agent.max_model_calls_per_batch)
        self.prompt = load_agent_prompt(agent.prompt_version)
        self.prompt_hash = sha256_hex(self.prompt)
        # Query translation (retrieval.query_translation): same model, cache and call budget as the agent.
        self.translator: QueryTranslator | None = None
        if config.retrieval.query_translation.enabled:
            self.translator = QueryTranslator(client, agent, config.retrieval.query_translation, cache=self.cache,
                                              take_budget=self.budget.take)

    def identity(self) -> dict[str, Any]:
        a = self.agent
        return {
            **({"query_translation": self.translator.identity()} if self.translator is not None else {}),
            "name": self.name,
            "model": a.model,
            "provider": a.provider,
            # Same model name behind another router may be a different model: keep their answers apart.
            **({"base_url": a.base_url} if a.base_url else {}),
            **({"base_url_env": a.base_url_env} if a.base_url_env else {}),
            "temperature": a.temperature,
            "max_output_tokens": a.max_output_tokens,
            "prompt_version": a.prompt_version,
            "prompt_hash": self.prompt_hash,
            "max_steps": a.max_steps,
            "max_queries_per_search": a.max_queries_per_search,
            "max_context_chars": a.max_context_chars,
            "max_scope_note_chars": a.max_scope_note_chars,
        }

    # ------------------------------------------------------------- loop

    def adjudicate(
        self, request: AlignmentRequest, candidates: list[Candidate], index: CandidateIndex, *, cross_lingual: bool
    ) -> Adjudication:
        shown: dict[str, Candidate] = {}
        for cand in candidates:
            shown[f"c{len(shown) + 1}"] = cand
        messages = [
            {"role": "system", "content": self.prompt},
            {"role": "user", "content": self._dump({
                "task": "ALIGN_MENTION",
                "max_steps": self.agent.max_steps,
                "step": 1,
                "final_step": self.agent.max_steps == 1,
                "mention": self._mention_card(request),
                "candidates": [self._card(cid, c, index, request.language) for cid, c in shown.items()],
            })},
        ]
        steps: list[AgentStep] = []
        extra: list[Candidate] = []
        for step_no in range(1, self.agent.max_steps + 1):
            final = step_no == self.agent.max_steps
            raw, meta = self._call(messages, steps, step_no)
            cache_key = meta.pop("cache_key")
            try:
                action = self._parse(raw, shown, final=final)
            except _InvalidOutput as err:
                steps.append(AgentStep(step_no=step_no, action="INVALID", raw_output=raw, error_code=err.code, **meta))
                if final:
                    raise AdjudicationFailed(f"AGENT_OUTPUT_INVALID:{err.code}", retryable=False, steps=steps) from None
                messages += [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": self._dump({
                        "error": err.code, "message": err.message, "step": step_no + 1,
                        "final_step": step_no + 1 == self.agent.max_steps,
                    })},
                ]
                continue
            if not meta["cached"]:
                # Only well-formed answers are cached, so a malformed one is retried next time.
                self.cache.put(cache_key, raw)
            if isinstance(action, _Search):
                queries = [q.text.strip() for q in action.queries]
                # Scoped to the ORIGINAL mention's language, not to the (usually English) query language.
                found, _ = index.search(
                    [Query(text=q, origin="AGENT_SEARCH", lang=l.language) for q, l in zip(queries, action.queries, strict=True)],
                    mention_language=request.language,
                )
                known = {c.target_uri for c in shown.values()}
                new = [c for c in found if c.target_uri not in known][: self.config.retrieval.max_candidates_for_adjudication]
                new_ids = []
                for cand in new:
                    cid = f"c{len(shown) + 1}"
                    shown[cid] = cand
                    new_ids.append(cid)
                    extra.append(cand)
                steps.append(AgentStep(
                    step_no=step_no, action="SEARCH", raw_output=raw, parsed=action.model_dump(mode="json"),
                    queries=queries, new_candidate_uris=[c.target_uri for c in new], **meta,
                ))
                messages += [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": self._dump({
                        "observation": {
                            "queries": queries,
                            "new_candidates": [self._card(cid, shown[cid], index, request.language) for cid in new_ids],
                            "note": "No new candidates." if not new_ids else f"{len(new_ids)} new candidates.",
                        },
                        "step": step_no + 1,
                        "final_step": step_no + 1 == self.agent.max_steps,
                    })},
                ]
                continue
            steps.append(AgentStep(step_no=step_no, action="DECIDE", raw_output=raw, parsed=action.model_dump(mode="json"), **meta))
            return self._adjudication(action, shown, extra, steps)
        raise AdjudicationFailed("AGENT_NO_DECISION", retryable=False, steps=steps)  # pragma: no cover

    # ---------------------------------------------------------- model call

    def _call(self, messages: list[dict[str, str]], steps: list[AgentStep], step_no: int) -> tuple[str, dict[str, Any]]:
        input_hash = stable_hash(messages)
        cache_key = stable_hash({**self.identity(), "input_hash": input_hash})
        meta: dict[str, Any] = dict(
            model_id=self.agent.model, temperature=self.agent.temperature,
            prompt_version=self.agent.prompt_version, prompt_hash=self.prompt_hash, input_hash=input_hash,
        )
        raw = self.cache.get(cache_key)
        if raw is not None:
            return raw, {**meta, "cached": True, "cache_key": cache_key}
        try:
            self.budget.take()
        except AdjudicationFailed as exc:
            raise AdjudicationFailed(exc.code, retryable=True, steps=steps) from None
        try:
            completion = self.client.complete(
                model=str(self.agent.model), messages=messages,
                temperature=self.agent.temperature, max_tokens=self.agent.max_output_tokens,
            )
        except Exception as exc:  # provider down / HTTP error: retry later, never guess
            # The HTTP status, when there is one (e.g. 400 = a content filter refused the input), tells a
            # refusal (asking again gives the same answer) from a lack of requests or a provider outage.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            name = type(exc).__name__ + (f":{status}" if status is not None else "")
            steps.append(AgentStep(step_no=step_no, action="ERROR", error_code=f"PROVIDER:{name}", **meta))
            raise AdjudicationFailed(f"AGENT_PROVIDER_ERROR:{name}", retryable=True, steps=steps) from exc
        return completion.text, {
            **meta, "model_version": completion.model_version, "usage": dict(completion.usage),
            "cached": False, "cache_key": cache_key,
        }

    # -------------------------------------------------------------- parse

    def _parse(self, raw: str, shown: dict[str, Candidate], *, final: bool) -> _Search | _Decide:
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
            if len(search.queries) > self.agent.max_queries_per_search:
                raise _InvalidOutput("TOO_MANY_QUERIES", f"At most {self.agent.max_queries_per_search} queries.")
            if any(len(q.text.strip()) > self.agent.max_query_chars or not q.text.strip() for q in search.queries):
                raise _InvalidOutput("QUERY_TOO_LONG", f"Each query must be 1-{self.agent.max_query_chars} characters.")
            return search

        if decide.selected_candidate_id is not None and decide.selected_candidate_id not in shown:
            raise _InvalidOutput("UNKNOWN_CANDIDATE_ID", f"selected_candidate_id must be one of {sorted(shown)} or null.")
        ids = [j.candidate_id for j in decide.judgements]
        if unknown := sorted(set(ids) - set(shown)):
            raise _InvalidOutput("UNKNOWN_CANDIDATE_ID", f"Unknown candidate ids {unknown}.")
        if len(ids) != len(set(ids)):
            raise _InvalidOutput("DUPLICATE_JUDGEMENT", "One judgement per candidate.")
        if not final:
            # Contradictions get one repair; on the final step the invariants downgrade them instead.
            problem = _contradiction(decide, {j.candidate_id: j.relation for j in decide.judgements})
            if problem:
                raise _InvalidOutput("INCONSISTENT_DECISION", problem)
        return decide

    # ---------------------------------------------------------- results

    def _adjudication(
        self, decide: _Decide, shown: dict[str, Candidate], extra: list[Candidate],
        steps: list[AgentStep],
    ) -> Adjudication:
        by_id = {j.candidate_id: j for j in decide.judgements}
        judgements = {
            cand.target_uri: Judgement(by_id[cid].relation, by_id[cid].certainty) if cid in by_id
            else Judgement(CandidateRelation.UNKNOWN)
            for cid, cand in shown.items()
        }
        codes = ["AGENT_DECISION"]
        if any(cid not in by_id for cid in shown):
            codes.append("CANDIDATE_NOT_JUDGED")
        if extra:
            codes.append("AGENT_SEARCHED")
        selected = shown[decide.selected_candidate_id].target_uri if decide.selected_candidate_id else None
        status = AlignmentStatus.ABSTAINED if decide.mapping_type is MappingType.AMBIGUOUS else AlignmentStatus.ADJUDICATED
        return Adjudication(
            mapping_type=decide.mapping_type,
            selected_uri=selected,
            judgements=judgements,
            explanation=decide.reason.strip()[:_MAX_REASON_CHARS],
            adjudicator=self.name,
            status=status,
            reason_codes=codes,
            uncertainty_notes=[u.strip()[:_MAX_NOTE_CHARS] for u in decide.uncertainties[:5] if u.strip()],
            model_version=next((s.model_version for s in reversed(steps) if s.model_version), self.agent.model),
            prompt_version=self.agent.prompt_version,
            extra_candidates=extra,
            steps=steps,
        )

    # ------------------------------------------------------------- cards

    @staticmethod
    def _dump(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _mention_card(self, request: AlignmentRequest) -> dict[str, Any]:
        card: dict[str, Any] = {
            "surface": request.surface,
            "entity_type": request.entity_type,
            "language": request.language,
            "context": request.context[: self.agent.max_context_chars],
        }
        if request.context_mention_start is not None:
            card["mention_offset_in_context"] = request.context_mention_start
        if request.expansions:
            card["linked_surfaces"] = [{"surface": e.surface, "link": e.link_type} for e in request.expansions]
        if request.hints:
            card["extracted_records"] = [h.model_dump(exclude_none=True) for h in request.hints[:6]]
        return card

    def _card(self, cid: str, cand: Candidate, index: CandidateIndex, mention_language: str) -> dict[str, Any]:
        info = cand.info
        # Only surfaces the mention's language may be compared with (no VI<->ZH, local-layer-design.md §4).
        entries = index.entries_for(cand.target_uri, mention_language=mention_language)
        same = [e for e in entries if e.role is not EntryRole.SUBORDINATE_CONCEPT_TERM]
        sub = [e for e in entries if e.role is EntryRole.SUBORDINATE_CONCEPT_TERM]
        card: dict[str, Any] = {
            "candidate_id": cid,
            "kind": _RECORD_KIND.get(info.record_type, info.record_type),
            "preferred_label": info.label,
            "terms": [{"text": e.surface, "lang": e.lang} for e in same[:_MAX_TERMS_PER_CARD]],
            "found_by": sorted({f"{m.method}:{m.query.origin.lower()}" for m in cand.matches}),
        }
        if sub:
            card["subordinate_concepts"] = [
                {"text": e.surface, "relation_to_record": (e.concept_relation.name if e.concept_relation else "UNSPECIFIED")}
                for e in sub[:_MAX_SUBORDINATE_PER_CARD]
            ]
        if info.tree_numbers:
            card["tree_numbers"] = list(info.tree_numbers)
        if info.parent_labels:
            card["parents"] = list(info.parent_labels)
        if info.scope_note and self.agent.max_scope_note_chars:
            card["scope_note"] = info.scope_note[: self.agent.max_scope_note_chars]
        if info.status:
            card["status"] = info.status
        if surface_matches(cand):
            card["surface_is_a_listed_term"] = True
        return card


def _contradiction(decide: _Decide, relations: dict[str, CandidateRelation]) -> str | None:
    mapping, sel = decide.mapping_type, decide.selected_candidate_id
    if mapping in RESOLVABLE_MAPPING_TYPES:
        if sel is None:
            return f"{mapping.value} needs selected_candidate_id."
        if relations.get(sel) not in (CandidateRelation.EXACT, CandidateRelation.SYNONYM):
            return f"{mapping.value} needs the selected candidate's relation to be EXACT or SYNONYM."
        if any(r in (CandidateRelation.EXACT, CandidateRelation.SYNONYM) for c, r in relations.items() if c != sel):
            return "Only one candidate can be EXACT/SYNONYM; otherwise the mapping is AMBIGUOUS."
    if mapping in (MappingType.NIL, MappingType.AMBIGUOUS, MappingType.COMPOSITE) and sel is not None:
        return f"{mapping.value} must have selected_candidate_id null."
    if mapping is MappingType.NIL and any(r in (CandidateRelation.EXACT, CandidateRelation.SYNONYM) for r in relations.values()):
        return "NIL contradicts a candidate judged EXACT/SYNONYM."
    return None
