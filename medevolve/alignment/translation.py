"""Query translation — cross-lingual candidate retrieval for vi/zh mentions (decision-log 2026-11-29).

MeSH labels are English, and the alignment agent rarely used its English SEARCH tool on its own (37 of
1,410 mentions in the 2026-11-28 VietMedKG run): VI mentions such as "dạ dày" or "sinh thiết" never saw
Stomach or Biopsy and became new local concepts. This step asks the agent's model, before adjudication,
for up to N English search terms per mention, many mentions per call. The terms only feed retrieval
(`Query(origin="TRANSLATION")`): they are never identity evidence, so the adjudicator still decides and
`enforce_invariants` flags an equivalence that rests on them (EQUIVALENCE_WITHOUT_TERM_MATCH).

Answers are cached per item (model + prompt + surface + entity type + language + context), so a surface
gets the same terms whatever batch it is asked in, and a replay makes no call. Only well-formed entries
are cached; an item the model left out is asked once more, then reported as missing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from medevolve.alignment.config import AgentConfig, QueryTranslationConfig
from medevolve.domain.hashing import sha256_hex, stable_hash
from medevolve.llm import ChatClient, ResponseCache, strip_json_fence

PROMPT_DIR = Path(__file__).parent / "prompts"


class TranslationFailed(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TranslationItem:
    surface: str
    entity_type: str
    language: str
    context: str = ""

    def card(self, item_id: str) -> dict[str, Any]:
        card = {"id": item_id, "surface": self.surface, "entity_type": self.entity_type, "language": self.language}
        if self.context:
            card["context"] = self.context
        return card


def load_translation_prompt(config: QueryTranslationConfig) -> str:
    path = PROMPT_DIR / f"{config.prompt_version}.txt"
    if not path.is_file():
        raise ValueError(f"unknown query translation prompt_version {config.prompt_version!r}")
    return path.read_text(encoding="utf-8").replace("{max_terms}", str(config.max_terms))


class QueryTranslator:
    name = "query-translator"

    def __init__(self, client: ChatClient, agent: AgentConfig, config: QueryTranslationConfig, *,
                 cache: ResponseCache, take_budget: Any = None):
        self.client, self.agent, self.config, self.cache = client, agent, config, cache
        self.take_budget = take_budget  # callable raising when the batch's call budget is spent
        self.prompt = load_translation_prompt(config)
        self.prompt_hash = sha256_hex(self.prompt)

    def identity(self) -> dict[str, Any]:
        a = self.agent
        return {
            "name": self.name, "model": a.model, "provider": a.provider,
            **({"base_url": a.base_url} if a.base_url else {}),
            **({"base_url_env": a.base_url_env} if a.base_url_env else {}),
            "temperature": a.temperature, "prompt_version": self.config.prompt_version,
            "prompt_hash": self.prompt_hash, "max_terms": self.config.max_terms,
            "max_query_chars": a.max_query_chars,
        }

    def item_key(self, item: TranslationItem) -> str:
        return stable_hash({**self.identity(), "item": item.card("")})

    def translate(self, items: list[TranslationItem]) -> dict[TranslationItem, list[str]]:
        """Terms per item. Items still missing after one retry are absent from the result; a provider or
        budget failure raises `TranslationFailed` (cached items are returned first by the caller's retry)."""
        out: dict[TranslationItem, list[str]] = {}
        todo: list[TranslationItem] = []
        for item in dict.fromkeys(items):
            raw = self.cache.get(self.item_key(item))
            if raw is not None:
                out[item] = json.loads(raw)
            else:
                todo.append(item)
        size = self.config.batch_size
        for start in range(0, len(todo), size):
            batch = todo[start:start + size]
            for _attempt in range(2):
                got = self._ask(batch)
                for item, terms in got.items():
                    self.cache.put(self.item_key(item), json.dumps(terms, ensure_ascii=False))
                    out[item] = terms
                batch = [i for i in batch if i not in got]
                if not batch:
                    break
        return out

    def _ask(self, batch: list[TranslationItem]) -> dict[TranslationItem, list[str]]:
        ids = {f"t{n}": item for n, item in enumerate(batch, start=1)}
        messages = [
            {"role": "system", "content": self.prompt},
            {"role": "user", "content": json.dumps({"task": "TRANSLATE_SEARCH_TERMS",
                                                    "items": [item.card(i) for i, item in ids.items()]},
                                                   ensure_ascii=False, sort_keys=True)},
        ]
        if self.take_budget is not None:
            try:
                self.take_budget()
            except Exception as exc:
                raise TranslationFailed(getattr(exc, "code", "QUERY_TRANSLATION_BUDGET_EXHAUSTED")) from exc
        try:
            completion = self.client.complete(model=str(self.agent.model), messages=messages,
                                              temperature=self.agent.temperature, max_tokens=self.agent.max_output_tokens)
        except Exception as exc:  # provider down / request cap / replay cache miss: never guess
            raise TranslationFailed(f"QUERY_TRANSLATION_PROVIDER_ERROR:{type(exc).__name__}") from exc
        return self._parse(completion.text, ids)

    def _parse(self, raw: str, ids: dict[str, TranslationItem]) -> dict[TranslationItem, list[str]]:
        try:
            data = json.loads(strip_json_fence(raw))
        except ValueError:
            return {}
        entries = data.get("translations") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return {}
        out: dict[TranslationItem, list[str]] = {}
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("id") not in ids or not isinstance(entry.get("terms"), list):
                continue
            terms = []
            for term in entry["terms"]:
                if isinstance(term, str) and 0 < len(term.strip()) <= self.agent.max_query_chars:
                    terms.append(" ".join(term.split()))
            out[ids[entry["id"]]] = list(dict.fromkeys(terms))[: self.config.max_terms]
        return out
