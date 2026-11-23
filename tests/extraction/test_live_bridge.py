"""Module 1/2 store → record stream → cycles with Module 3 live (scripts/run_live.py plumbing).

The extraction is produced by the provider double (no model call); this checks the bridge, not quality.
"""

import json

from medevolve.alignment import AlignmentPolicyConfig
from medevolve.evaluation import Variant, run_experiment
from medevolve.extraction.runtime import BaselineRuntime
from medevolve.llm import FileResponseCache
from medevolve.mesh import kg_mesh_records, load_mesh_json
from medevolve.orchestration import ServiceAligner, approve_all
from medevolve.orchestration.live import stream_from_extraction_store, stream_to_json
from medevolve.orchestration.stream import load_stream
from medevolve.validation import ValidationPolicyConfig

from .provider_double import ProviderDouble, prose_input

MESH = "tests/fixtures/alignment/mesh_snapshot.json"


def _completed_run(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch, "vi")
    result = BaselineRuntime(repository, profile, ProviderDouble(profile).backend).run(run["run_id"])
    assert result["status"] == "COMPLETED", result
    return pipeline, profile, run


def test_store_becomes_a_verified_record_stream(lab, monkeypatch, tmp_path):
    pipeline, profile, run = _completed_run(lab, monkeypatch)
    stream, report = stream_from_extraction_store(experiment_config=pipeline.experiment, extraction_profile=profile,
                                                  mesh_snapshot_id="mesh-x")
    assert [u["extraction_run_id"] for u in report.used] == [run["run_id"]] and not report.skipped
    (record,), (extraction,) = stream.records, stream.extractions
    assert record.record_id == extraction.document_version_id == run["document_version_id"]
    # Offsets of Module 2 point into exactly this text.
    for span in extraction.evidence_spans:
        assert record.text[span.start_char:span.end_char] == span.quote
    assert [s.source_id for s in stream.sources] == [record.source_id]

    path = tmp_path / "stream.json"
    path.write_text(json.dumps(stream_to_json(stream, note="test"), ensure_ascii=False), encoding="utf-8")
    replayed = load_stream(path)
    assert replayed.extractions == stream.extractions and replayed.records == stream.records


def test_cycles_run_module3_live_on_the_store(lab, monkeypatch):
    pipeline, profile, run = _completed_run(lab, monkeypatch)
    mesh = load_mesh_json(MESH)
    stream, _ = stream_from_extraction_store(experiment_config=pipeline.experiment, extraction_profile=profile,
                                             mesh_snapshot_id=mesh.snapshot_id)
    kg = {"revision": 1, "mesh_snapshot_id": mesh.snapshot_id, "mesh_records": kg_mesh_records(mesh),
          "local_concepts": [], "lexical_terms": [], "descriptions": [], "claims": []}
    done = run_experiment(stream, kg, Variant.FULL, validation_config=ValidationPolicyConfig(),
                          review=approve_all, aligner=ServiceAligner(mesh, config=AlignmentPolicyConfig()))
    (report,) = done.runner.reports
    assert not report.refused_extractions
    mentions = {m.mention_id for m in stream.extractions[0].mentions}
    assert {mid for _, mid in done.runner.alignment_log} == mentions
    assert report.new_proposals > 0 and report.steps


def test_request_cap_is_shared_across_runs_and_taken_before_sending(tmp_path):
    import httpx
    import pytest

    from medevolve.llm import CappedChatClient, ChatCompletion, RequestCapExceeded

    sent = []

    class Inner:
        def complete(self, **kwargs):
            sent.append(kwargs)
            if len(sent) == 2:
                request = httpx.Request("POST", "http://router/v1/chat/completions")
                raise httpx.HTTPStatusError("bad", request=request,
                                            response=httpx.Response(400, text="response_format unsupported", request=request))
            return ChatCompletion(text="{}")

    ledger = tmp_path / "requests.json"
    call = {"model": "m", "messages": [], "temperature": 0, "max_tokens": 10}
    CappedChatClient(Inner(), max_requests=2, ledger_path=ledger).complete(**call)
    second = CappedChatClient(Inner(), max_requests=2, ledger_path=ledger)  # a new run sees the first request
    with pytest.raises(httpx.HTTPStatusError):
        second.complete(**call)
    with pytest.raises(RequestCapExceeded):
        CappedChatClient(Inner(), max_requests=2, ledger_path=ledger).complete(**call)
    assert len(sent) == 2
    calls = json.loads(ledger.read_text(encoding="utf-8"))["calls"]
    assert [c["status"] for c in calls] == ["OK", "ERROR:HTTPStatusError"]
    assert calls[1]["http_status"] == 400 and "response_format" in calls[1]["error_body"]


def test_exchange_client_round_trip_and_cap_counts_pending(tmp_path):
    import pytest

    from medevolve.llm import AnswerPending, ExchangeChatClient, RequestCapExceeded

    client = ExchangeChatClient(tmp_path, max_answers=2, responder="exchange:test")
    ask = lambda q: client.complete(model="m", temperature=0, max_tokens=9, messages=[{"role": "user", "content": q}])  # noqa: E731
    with pytest.raises(AnswerPending) as first:
        ask("q1")
    with pytest.raises(AnswerPending):
        ask("q1")  # same question, same key: not a second request
    with pytest.raises(AnswerPending):
        ask("q2")
    with pytest.raises(RequestCapExceeded):
        ask("q3")  # 2 pending already fill the cap
    key = str(first.value)
    pending = json.loads((tmp_path / "pending" / f"{key}.json").read_text(encoding="utf-8"))
    assert pending["messages"] == [{"role": "user", "content": "q1"}] and pending["answer_file"] == f"answers/{key}.txt"
    (tmp_path / "answers").mkdir()
    (tmp_path / "answers" / f"{key}.txt").write_text('{"action": "DECIDE"}', encoding="utf-8")
    out = ask("q1")
    assert out.text == '{"action": "DECIDE"}' and out.model_version == "exchange:test"
    assert client.answered() == [key] and len(client.waiting()) == 1


def test_file_response_cache_survives_a_restart(tmp_path):
    path = tmp_path / "cache.json"
    FileResponseCache(path).put("k", '{"action": "DECIDE"}')
    assert FileResponseCache(path).get("k") == '{"action": "DECIDE"}'
