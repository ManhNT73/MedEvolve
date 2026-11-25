"""A reprocess reuses its lineage's validated responses (no model call), with the new run's IDs."""

import json

import pytest

from medevolve.extraction.reporting import verify_result
from medevolve.extraction.reuse import RUN_DERIVED_ID, Ambiguous, LineageResponses, pair_ids, request_key
from medevolve.extraction.runtime import BaselineRuntime

from .provider_double import ProviderDouble, prose_input


def test_request_key_ignores_run_derived_ids_and_max_tokens(lab, monkeypatch):
    _, _, profile, _ = prose_input(lab, monkeypatch)
    backend = profile.config.backend
    a = {"model": "x", "max_tokens": 10, "messages": [{"role": "user", "content": '{"unit_id":"unit_' + "a" * 32 + '","ids":["m_' + "b" * 32 + '","range_' + "c" * 24 + '"]}'}]}
    b = {"model": "x", "max_tokens": 99, "messages": [{"role": "user", "content": '{"unit_id":"unit_' + "1" * 32 + '","ids":["m_' + "2" * 32 + '","range_' + "c" * 24 + '"]}'}]}
    c = {"model": "x", "max_tokens": 10, "messages": [{"role": "user", "content": '{"unit_id":"unit_' + "1" * 32 + '","ids":["m_' + "2" * 32 + '","range_' + "d" * 24 + '"]}'}]}
    assert request_key(backend, "EXTRACT", a)[0] == request_key(backend, "EXTRACT", b)[0]
    assert request_key(backend, "EXTRACT", a)[0] != request_key(backend, "CHECK", a)[0]
    assert request_key(backend, "EXTRACT", a)[0] != request_key(backend, "EXTRACT", c)[0]  # document-level range IDs are content


def test_reprocess_replays_validated_responses_without_calling_the_model(lab, monkeypatch):
    _, repository, profile, first = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile)
    assert BaselineRuntime(repository, profile, provider.backend).run(first["run_id"])["status"] == "COMPLETED"
    calls = len(provider.posts)
    assert calls > 0

    second = repository.enqueue_version(first["document_version_id"], profile, variant="EXT-B1-DIRECT", generation=1, parent_run_id=first["run_id"])
    with repository.state.transaction():  # what `reprocess --reuse-responses` records; without it a reprocess calls the model
        repository.state.db.execute("UPDATE extraction_runs SET checkpoint=json_set(checkpoint,'$.reuse_lineage',json('true')) WHERE run_id=?", (second["run_id"],))
    replay = ProviderDouble(profile)
    report = BaselineRuntime(repository, profile, replay.backend).run(second["run_id"])
    assert report["status"] == "COMPLETED" and replay.posts == []
    attempts = repository.state.rows("SELECT * FROM extraction_attempts WHERE run_id=? AND kind!='REVIEW'", (second["run_id"],))
    assert len(attempts) == calls and {a["accounting_status"] for a in attempts} == {"REUSED"}
    budget = report["budget"]
    assert budget["calls"] == 0 and budget["reused_calls"] == calls
    # Responses carry the new run's IDs, so the published result verifies on its own.
    first_ids = {i for a in repository.state.rows("SELECT response_uri FROM extraction_attempts WHERE run_id=?", (first["run_id"],))
                 for i in RUN_DERIVED_ID.findall(repository.artifacts.read(a["response_uri"]).decode())}
    for a in attempts:
        response = repository.artifacts.load(a["response_uri"])
        assert response["reused_from_attempt_id"] and not set(RUN_DERIVED_ID.findall(response.get("content") or "")) & first_ids
    assert verify_result(repository, second["run_id"], profile).extraction_run_id == second["run_id"]


# --- items that differ only in their IDs (real case: Addison CHECK requests, 2026-11-25) -----------------

def _ids(run):
    """Run-derived IDs of one run: same entity -> different hex per run, like identity("m", run_id, ...)."""
    def make(prefix, name):
        return f"{prefix}_" + format(abs(hash((run, name))) % 16**32, "032x")
    return make


def _check_body(run, links, *, link_order=None):
    """A CHECK request: three mentions and COREFERS_TO links between them (by mention name)."""
    i = _ids(run)
    surfaces = {"A": ("Bệnh Addison", 0), "B": ("bệnh Addison", 40), "C": ("tình trạng này", 80)}
    mentions = [{"mention_id": i("m", n), "surface": s, "start_char": o, "end_char": o + len(s),
                 "entity_type": "DISEASE_OR_SYNDROME"} for n, (s, o) in surfaces.items()]
    items = [{"mention_link_id": i("ml", f"{a}{b}"), "from_mention_id": i("m", a), "to_mention_id": i("m", b),
              "link_type": "COREFERS_TO", "evidence_ids": [i("ev", f"{a}{b}")], "extraction_status": "READY_FOR_ALIGNMENT"}
             for a, b in links]
    if link_order:
        items = [items[k] for k in link_order]
    # Same quote for every span: the spans tie too, and are told apart only once the links are paired.
    spans = [{"evidence_id": i("ev", f"{a}{b}"), "quote": "Addison"} for a, b in links]
    ids = [m["mention_id"] for m in mentions] + [x["mention_link_id"] for x in items]
    content = {"unit_id": i("unit", "u"), "record_ids": ids,
               "records": {"evidence_spans": spans, "mention_links": items, "mentions": mentions}}
    return {"model": "x", "messages": [{"role": "user", "content": json.dumps(content, ensure_ascii=False)}]}


def test_links_that_differ_only_in_their_ids_are_paired_through_the_mentions(lab, monkeypatch):
    _, _, profile, _ = prose_input(lab, monkeypatch)
    backend = profile.config.backend
    old = _check_body("run-old", [("B", "A"), ("C", "A")])
    new = _check_body("run-new", [("B", "A"), ("C", "A")], link_order=[1, 0])  # another run, another order
    (old_key, old_ordered), (new_key, new_ordered) = request_key(backend, "CHECK", old), request_key(backend, "CHECK", new)
    assert old_key == new_key  # used to raise Ambiguous: the two links are identical once IDs are blanked
    mapping = pair_ids(old_ordered, new_ordered)
    o, n = _ids("run-old"), _ids("run-new")
    assert mapping[o("ml", "BA")] == n("ml", "BA") and mapping[o("ml", "CA")] == n("ml", "CA")
    assert mapping[o("ev", "CA")] == n("ev", "CA") and mapping[o("m", "C")] == n("m", "C")

    # End to end through the index: the stored checker verdict is rewritten onto the right link.
    responses = LineageResponses.__new__(LineageResponses)
    responses.any_model = False
    stored = {"content": json.dumps({"supported": [o("ml", "CA")], "unsupported": [o("ml", "BA")]})}
    responses.index = {old_key: ("ext_call_" + "0" * 32, old_ordered, stored)}
    response, _ = responses.lookup("CHECK", new, backend)
    assert json.loads(response["content"]) == {"supported": [n("ml", "CA")], "unsupported": [n("ml", "BA")]}


def test_ties_are_never_paired_by_guessing(lab, monkeypatch):
    _, _, profile, _ = prose_input(lab, monkeypatch)
    backend = profile.config.backend
    # Same key, different structure: B->A, C->A versus B->A, C->B. The links cannot be paired consistently.
    old = request_key(backend, "CHECK", _check_body("run-old", [("B", "A"), ("C", "A")]))
    new = request_key(backend, "CHECK", _check_body("run-new", [("B", "A"), ("C", "B")]))
    assert old[0] == new[0]
    with pytest.raises(Ambiguous):
        pair_ids(old[1], new[1])
    # Two links between the same mentions: nothing tells them apart, so no reuse.
    old = request_key(backend, "CHECK", _check_body("run-old", [("B", "A"), ("B", "A")]))
    new = request_key(backend, "CHECK", _check_body("run-new", [("B", "A"), ("B", "A")]))
    with pytest.raises(Ambiguous):
        pair_ids(old[1], new[1])
