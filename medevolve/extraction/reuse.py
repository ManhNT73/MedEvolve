"""Reuse validated model responses: along a reprocess lineage (a run and its `parent_run_id` ancestors),
or store-wide (`scope="store"`: every other run of the store, e.g. a new version of a document whose
unchanged paragraphs were already extracted, or the cycle pipeline re-running a document).

A reprocess is a new run: unit, record, evidence and action IDs are derived from the run ID, so the same
question to the model carries different IDs (and lists sorted by ID come out in a different order). The
request is therefore compared in a run-neutral form: JSON message contents are parsed, every run-derived
ID is blanked, lists are ordered by their blanked content, and `max_tokens` is dropped (a response that
stopped normally under a smaller ceiling is valid under a larger one). Key = backend identity
(model/provider/revision/endpoint) + call kind + that form, i.e. "model + prompt + input".

On a hit, the stored and the new request are walked in parallel to pair old IDs with new ones, and the
stored response is rewritten with the new IDs. Anything ambiguous (two list items identical once IDs are
blanked, different ID counts, an ID in the response that the request does not explain) is not reused.
Only VALIDATED attempts are indexed; the replay is recorded as its own attempt (`accounting_status=
'REUSED'`, zero cost, `reused_from_attempt_id`) and the gates run again on it. Timeouts, provider errors and
invalid outputs are never reused. Store-wide, runs that a reviewer REJECTED are not a source.
"""
from __future__ import annotations

import json
import re

from medevolve.ingestion.models import canonical, digest

RUN_DERIVED_ID = re.compile(r"\b(?:ext_call|unit|action|ext|ev|ml|m|d|c)_[0-9a-f]{32}\b")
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


def _ordered(value):
    """Same structure, lists sorted by their ID-blanked content (ambiguous ties raise)."""
    if isinstance(value, dict):
        return {k: _ordered(v) for k, v in value.items()}
    if isinstance(value, list):
        if value and all(isinstance(v, str) and RUN_DERIVED_ID.fullmatch(v) for v in value):
            return {IDSET: sorted(value)}  # a list of bare IDs: compared as a set once the other IDs are paired
        items = [_ordered(v) for v in value]
        keyed = [(canonical(_blank(v)).decode(), v) for v in items]
        blanked = [k for k, _ in keyed]
        if len(set(blanked)) != len(blanked) and any(RUN_DERIVED_ID.search(json.dumps(v, ensure_ascii=False)) for v in items):
            raise Ambiguous("list items identical once IDs are blanked")
        return [v for _, v in sorted(keyed, key=lambda kv: kv[0])]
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


def _pair(old, new, mapping, deferred):
    if isinstance(old, dict) and IDSET in old and isinstance(new, dict) and IDSET in new:
        deferred.append((old[IDSET], new[IDSET]))
    elif isinstance(old, dict) and isinstance(new, dict) and old.keys() == new.keys():
        for k in old:
            _pair(old[k], new[k], mapping, deferred)
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for a, b in zip(old, new):
            _pair(a, b, mapping, deferred)
    elif isinstance(old, str) and isinstance(new, str):
        a, b = RUN_DERIVED_ID.findall(old), RUN_DERIVED_ID.findall(new)
        if len(a) != len(b):
            raise Ambiguous("ID count differs")
        for x, y in zip(a, b):
            if mapping.setdefault(x, y) != y:
                raise Ambiguous("one old ID maps to two new IDs")
    elif _blank(old) != _blank(new):
        raise Ambiguous("structure differs")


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
            for row in state.rows("SELECT attempt_id,kind,request_uri,response_uri FROM extraction_attempts WHERE run_id=? AND status='VALIDATED' AND kind!='REVIEW' AND response_uri IS NOT NULL ORDER BY created_at", (ancestor,)):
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
            mapping, deferred = {}, []
            _pair(old_ordered, ordered, mapping, deferred)
            for old_ids, new_ids in deferred:
                if len(old_ids) != len(new_ids) or any(i not in mapping for i in old_ids) or sorted(mapping[i] for i in old_ids) != sorted(new_ids):
                    raise Ambiguous("ID list does not match once paired")
            response = dict(stored)
            if isinstance(response.get("content"), str):
                response["content"] = _rewrite(response["content"], mapping)
            if isinstance(response.get("tool_calls"), list):
                response["tool_calls"] = json.loads(_rewrite(json.dumps(response["tool_calls"], ensure_ascii=False), mapping))
        except Ambiguous:
            return None
        response["reused_from_attempt_id"] = source_attempt
        return response, source_attempt
