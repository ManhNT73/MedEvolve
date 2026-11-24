"""Module 2 through a file exchange (a sub-agent answers request files); cross-model lineage reuse."""

import json
import threading
from dataclasses import replace

import pytest

from medevolve.extraction.backends.exchange import ExchangeBackend
from medevolve.extraction.config import load_profile
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.models import SupportCheck
from medevolve.extraction.reuse import request_key

PROFILE = "configs/extraction/medical-vi-zh-subagent.yaml"


def _profile(tmp_path, timeout=5):
    profile = load_profile(PROFILE)
    backend = profile.config.backend.model_copy(update={"request_timeout_seconds": timeout, "exchange": profile.config.backend.exchange.model_copy(update={"directory": str(tmp_path)})})
    return replace(profile, config=profile.config.model_copy(update={"backend": backend}))


def test_send_waits_for_the_answer_file_and_decodes_it(tmp_path):
    backend = ExchangeBackend(_profile(tmp_path), poll_seconds=0.05)
    assert backend.preflight()["ready"]
    body = backend.body([{"role": "user", "content": "q"}], SupportCheck.model_json_schema(), "support_check")
    answer = {"schema_version": "1.0", "unit_id": "unit_x", "coverage_complete": True, "empty_supported": False, "verdicts": [], "uncertainty_notes": []}

    def responder():
        while not list((tmp_path / "pending").glob("*.json")):
            pass
        pending = next((tmp_path / "pending").glob("*.json"))
        request = json.loads(pending.read_text(encoding="utf-8"))
        assert request["messages"][-1]["role"] == "system"  # the schema is stated for the responder
        (tmp_path / "answers").mkdir(exist_ok=True)
        (tmp_path / request["answer_file"]).write_text("```json\n" + json.dumps(answer) + "\n```", encoding="utf-8")

    thread = threading.Thread(target=responder)
    thread.start()
    response = backend.send(body)
    thread.join()
    assert response["model"] == "claude-code-subagent:haiku" and backend.decode(response, SupportCheck).unit_id == "unit_x"


def test_no_answer_in_time_is_an_unknown_outcome(tmp_path):
    backend = ExchangeBackend(_profile(tmp_path, timeout=0.2), poll_seconds=0.05)
    backend.preflight()
    with pytest.raises(ExtractionError) as error:
        backend.send({"model": "m", "messages": [{"role": "user", "content": "q"}]})
    assert error.value.code == "MODEL_OUTCOME_UNKNOWN"


def test_cross_model_reuse_key_ignores_model_only_when_asked():
    router, subagent = load_profile("configs/extraction/medical-vi-zh-9router.yaml"), load_profile(PROFILE)
    a = {"model": "IR-benchmark", "messages": [{"role": "user", "content": "x"}]}
    b = {"model": "claude-code-subagent-haiku", "messages": [{"role": "user", "content": "x"}]}
    assert request_key(router.config.backend, "EXTRACT", a)[0] != request_key(subagent.config.backend, "EXTRACT", b)[0]
    assert request_key(router.config.backend, "EXTRACT", a, any_model=True)[0] == request_key(subagent.config.backend, "EXTRACT", b, any_model=True)[0]


def test_empty_supported_is_ignored_when_records_exist_but_still_required_for_empty_output():
    from types import SimpleNamespace

    from medevolve.extraction.gates import check_semantics
    from medevolve.extraction.models import SupportCheck

    unit = SimpleNamespace(unit_id="unit_x")
    empty = SimpleNamespace(record_ids=lambda: [], mentions=[])
    check = lambda **kw: SupportCheck.model_validate({"schema_version": "1.0", "unit_id": "unit_x", "coverage_complete": True, "verdicts": [], "uncertainty_notes": [], **kw})  # noqa: E731
    check_semantics(check(empty_supported=True), empty, None, unit)  # a valid empty extraction
    with pytest.raises(ExtractionError) as error:
        check_semantics(check(empty_supported=False), empty, None, unit)
    assert error.value.code == "SEMANTIC_COVERAGE_UNRESOLVED"
    one = SimpleNamespace(record_ids=lambda: ["m_" + "a" * 32], mentions=[])
    with pytest.raises(ExtractionError) as error:  # with records, verdicts are still required for each one
        check_semantics(check(empty_supported=True), one, None, unit)
    assert error.value.code == "CHECKER_REFERENCES_INVALID"
