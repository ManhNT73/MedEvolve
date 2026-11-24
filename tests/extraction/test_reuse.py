"""A reprocess reuses its lineage's validated responses (no model call), with the new run's IDs."""

from medevolve.extraction.reporting import verify_result
from medevolve.extraction.reuse import RUN_DERIVED_ID, request_key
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
