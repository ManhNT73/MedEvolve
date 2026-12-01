"""Reuse validated model responses: along a reprocess lineage (a run and its `parent_run_id` ancestors),
or store-wide (`scope="store"`: every other run of the store, e.g. a new version of a document whose
unchanged paragraphs were already extracted, or the cycle pipeline re-running a document).

A reprocess is a new run: unit, record, evidence and action IDs are derived from the run ID, so the same
question to the model carries different IDs (and lists sorted by ID come out in a different order). The
request is therefore compared in a run-neutral form: JSON message contents are parsed, every run-derived
ID is blanked, lists are ordered by their blanked content, and `max_tokens` is dropped (a response that
stopped normally under a smaller ceiling is valid under a larger one). Key = backend identity
(model/provider/revision/endpoint) + call kind + that form, i.e. "model + prompt + input".

On a hit, the stored and the new request are walked in parallel to pair old IDs with new ones (one to one),
and the stored response is rewritten with the new IDs. List items identical once IDs are blanked (two
COREFERS_TO links to the same mention) are paired through the IDs they reference, once those are paired
from content (`pair_ids`). Anything still ambiguous (items that cannot be told apart even then, different ID
counts, an ID in the response that the request does not explain) is not reused: never paired by guessing.
Only VALIDATED attempts are indexed; the replay is recorded as its own attempt (`accounting_status=
'REUSED'`, zero cost, `reused_from_attempt_id`) and the gates run again on it. Timeouts, provider errors and
invalid outputs are never reused. Store-wide, runs that a reviewer REJECTED are not a source.
"""
from __future__ import annotations

import json
import re

from medevolve.ingestion.models import canonical, digest

# `gate_…` (error/ready report IDs) digests a report that holds run-derived IDs: run-derived too, so a
# REPAIR request (it cites error_report_id) can be replayed in another run of the same unit.
RUN_DERIVED_ID = re.compile(r"\b(?:ext_call|unit|action|gate|ext|ev|ml|m|d|c)_[0-9a-f]{32}\b")
BLANK = "<<ID>>"
IDSET = "<<ID-SET>>"


class Ambiguous(ValueError):
    pass


def _blank(value):
    if isinstance(value, str):
        return RUN_DERIVED_ID.sub(BLANK, value)
    if isinstance(value, list):
        return [_blank(v) for v in value]
    if isinstance(value, dict):
        return {k: _blank(v) for k, v in value.items()}
    return value


def _key(value):
    return canonical(_blank(value)).decode()


def _has_ids(value):
    return bool(RUN_DERIVED_ID.search(json.dumps(value, ensure_ascii=False)))


def _ordered(value):
    """Same structure, lists sorted by their ID-blanked content.

    Items identical once blanked (e.g. two COREFERS_TO links that differ only in the mentions they point to)
    are a tie: the key does not need to tell them apart, `pair_ids` does, through the IDs it has paired."""
    if isinstance(value, dict):
        return {k: _ordered(v) for k, v in value.items()}
    if isinstance(value, list):
        if value and all(isinstance(v, str) and RUN_DERIVED_ID.fullmatch(v) for v in value):
            return {IDSET: sorted(value)}  # a list of bare IDs: compared as a set once the other IDs are paired
        return sorted((_ordered(v) for v in value), key=_key)
    return value


def _structured(body):
    material = {k: v for k, v in body.items() if k != "max_tokens"}
    messages = []
    for message in material.get("messages", []):
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                pass
        messages.append({**message, "content": content} if isinstance(message, dict) else message)
    return _ordered({**material, "messages": messages})


def request_key(backend_config, kind, body, *, any_model=False):
    """(content key, run-neutral ordered body) — raises Ambiguous when the body cannot be compared safely.
    `any_model`: the backend identity and the `model` field are left out (finishing a run on another model)."""
    if any_model:
        body = {k: v for k, v in body.items() if k != "model"}
    ordered = _structured(body)
    identity = None if any_model else {k: v for k, v in backend_config.model_dump(mode="json").items() if k in {"model_id", "provider", "revision", "endpoint", "exchange"}}
    return digest({"backend": identity, "kind": kind, "body": _blank(ordered)}), ordered


class _Pairing:
    """Old run-derived ID -> new ID, one to one, built by walking two requests with the same key."""

    def __init__(self):
        self.mapping, self.reverse, self.id_sets, self.ties = {}, {}, [], []

    def walk(self, old, new):
        if isinstance(old, dict) and IDSET in old and isinstance(new, dict) and IDSET in new:
            if len(old[IDSET]) == len(new[IDSET]) == 1:  # a one-element set pairs like a single ID
                self.walk(old[IDSET][0], new[IDSET][0])
            else:
                self.id_sets.append((old[IDSET], new[IDSET]))
        elif isinstance(old, dict) and isinstance(new, dict) and old.keys() == new.keys():
            for k in old:
                self.walk(old[k], new[k])
        elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
            keys = [_key(v) for v in old]
            if keys != [_key(v) for v in new]:
                raise Ambiguous("structure differs")
            start = 0
            while start < len(old):  # runs of equal keys: sorted lists, so ties are adjacent
                end = start + 1
                while end < len(old) and keys[end] == keys[start]:
                    end += 1
                if end - start == 1 or not _has_ids(old[start]):  # unique, or identical without IDs
                    for a, b in zip(old[start:end], new[start:end]):
                        self.walk(a, b)
                else:
                    self.ties.append((list(old[start:end]), list(new[start:end])))
                start = end
        elif isinstance(old, str) and isinstance(new, str):
            a, b = RUN_DERIVED_ID.findall(old), RUN_DERIVED_ID.findall(new)
            if len(a) != len(b):
                raise Ambiguous("ID count differs")
            for x, y in zip(a, b):
                if self.mapping.setdefault(x, y) != y or self.reverse.setdefault(y, x) != x:
                    raise Ambiguous("IDs do not pair one to one")
        elif _blank(old) != _blank(new):
            raise Ambiguous("structure differs")

    def _signature(self, value, known):
        """`value` with every ID replaced by `known(ID)` (BLANK when not paired yet); lists as multisets."""
        def translate(v):
            if isinstance(v, dict) and IDSET in v:
                return {IDSET: sorted(known(i) for i in v[IDSET])}
            if isinstance(v, dict):
                return {k: translate(x) for k, x in v.items()}
            if isinstance(v, list):
                return sorted((translate(x) for x in v), key=lambda x: canonical(x).decode())
            if isinstance(v, str):
                return RUN_DERIVED_ID.sub(lambda m: known(m.group(0)), v)
            return v
        return canonical(translate(value)).decode()

    def resolve_ties(self):
        """Pair tied items through the IDs they reference. An old item and a new item are paired when, with the
        IDs paired so far, their signature is unique on both sides (an item's true counterpart always has
        the same signature, so a unique match is forced). Repeats until every tie is resolved; when no
        unique match is left, raises Ambiguous: the requests are never paired by guessing."""
        old_known = lambda i: self.mapping.get(i, BLANK)  # noqa: E731
        new_known = lambda i: i if i in self.reverse else BLANK  # noqa: E731
        while self.ties:
            progress = False
            for group in list(self.ties):
                olds, news = group
                old_sigs = [self._signature(v, old_known) for v in olds]
                new_sigs = [self._signature(v, new_known) for v in news]
                for sig in [s for s in old_sigs if old_sigs.count(s) == 1 and new_sigs.count(s) == 1]:
                    i, j = old_sigs.index(sig), new_sigs.index(sig)
                    a, b = olds.pop(i), news.pop(j)
                    old_sigs.pop(i), new_sigs.pop(j)
                    self.walk(a, b)  # may add mappings, and ties nested inside the items
                    progress = True
                if not olds:
                    self.ties.remove(group)
            if not progress:
                raise Ambiguous("items identical once IDs are blanked cannot be told apart")
        for old_ids, new_ids in self.id_sets:
            if len(old_ids) != len(new_ids) or any(i not in self.mapping for i in old_ids) or sorted(self.mapping[i] for i in old_ids) != sorted(new_ids):
                raise Ambiguous("ID list does not match once paired")


def pair_ids(old, new):
    """Old run-derived ID -> new ID for two requests with the same key (`request_key`), or raises Ambiguous.

    Items that differ only in their IDs (two COREFERS_TO links to the same mention, say) are told apart by
    the IDs they reference once those are paired from content (mentions carry their quote and offsets)."""
    pairing = _Pairing()
    pairing.walk(old, new)
    pairing.resolve_ties()
    return pairing.mapping


def _rewrite(text, mapping):
    def sub(match):
        if match.group(0) not in mapping:
            raise Ambiguous("response cites an ID the request does not explain")
        return mapping[match.group(0)]
    return RUN_DERIVED_ID.sub(sub, text)


def lineage(state, run_id):
    """Ancestor run IDs (parent first), excluding `run_id` itself."""
    runs, seen = [], {run_id}
    row = state.one("SELECT parent_run_id FROM extraction_runs WHERE run_id=?", (run_id,))
    parent = row["parent_run_id"] if row else None
    while parent and parent not in seen:
        runs.append(parent)
        seen.add(parent)
        row = state.one("SELECT parent_run_id FROM extraction_runs WHERE run_id=?", (parent,))
        parent = row["parent_run_id"] if row else None
    return runs


def store_runs(state, run_id):
    """Every other run of the store, oldest first, except runs whose review ended in REJECT."""
    return [row["run_id"] for row in state.rows(
        "SELECT r.run_id FROM extraction_runs r WHERE r.run_id!=? AND NOT EXISTS ("
        "SELECT 1 FROM extraction_review_decisions d JOIN extraction_review_tasks t ON t.task_id=d.task_id "
        "WHERE t.run_id=r.run_id AND d.decision='REJECT') ORDER BY r.created_at,r.run_id", (run_id,))]


class LineageResponses:
    """Index of the validated responses of the lineage (or of the whole store), built once per run."""

    def __init__(self, state, artifacts, run_id, backend_config, *, any_model=False, scope="lineage"):
        if scope not in {"lineage", "store"}:
            raise ValueError("reuse scope must be 'lineage' or 'store'")
        self.index, self.any_model = {}, any_model
        for ancestor in (store_runs(state, run_id) if scope == "store" else lineage(state, run_id)):
            for row in state.rows("SELECT attempt_id,kind,request_uri,response_uri FROM extraction_attempts WHERE run_id=? AND status='VALIDATED' AND kind NOT IN ('REVIEW','RULE') AND response_uri IS NOT NULL ORDER BY created_at", (ancestor,)):
                try:
                    body, response = artifacts.load(row["request_uri"]), artifacts.load(row["response_uri"])
                    if not isinstance(body, dict) or not isinstance(response, dict) or response.get("human_review"):
                        continue
                    key, ordered = request_key(backend_config, row["kind"], body, any_model=any_model)
                except (FileNotFoundError, ValueError, OSError):
                    continue
                self.index.setdefault(key, (row["attempt_id"], ordered, response))

    def lookup(self, kind, body, backend_config):
        """(the stored response rewritten with this request's IDs, source attempt ID), or None."""
        try:
            key, ordered = request_key(backend_config, kind, body, any_model=self.any_model)
            hit = self.index.get(key)
            if hit is None:
                return None
            source_attempt, old_ordered, stored = hit
            mapping = pair_ids(old_ordered, ordered)
            response = dict(stored)
            if isinstance(response.get("content"), str):
                response["content"] = _rewrite(response["content"], mapping)
            if isinstance(response.get("tool_calls"), list):
                response["tool_calls"] = json.loads(_rewrite(json.dumps(response["tool_calls"], ensure_ascii=False), mapping))
        except Ambiguous:
            return None
        response["reused_from_attempt_id"] = source_attempt
        return response, source_attempt
