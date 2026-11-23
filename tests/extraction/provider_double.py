"""HTTP-level provider double; runtime never imports fixture generators."""
import json
import re
from dataclasses import replace

import httpx

import tests.support.environment as environment
from medevolve.extraction.backends.openrouter import OpenRouterBackend
from medevolve.extraction.config import load_profile
from medevolve.extraction.repository import ExtractionRepository


def prose_input(lab, monkeypatch, language="vi"):
    env, pipeline, source, _ = lab
    if language == "zh":
        source, _ = env.setup(pipeline, language)
    original = environment.article
    monkeypatch.setattr(environment, "article", lambda *args, **kwargs: re.sub(r"<table>.*?</table>", "", original(*args, **kwargs)))
    ingestion_run = pipeline.create_run(source.source_id)
    pipeline.baseline(ingestion_run)
    event = json.loads(pipeline.state.one("SELECT v.payload FROM document_versions v JOIN documents d ON d.document_id=v.document_id WHERE d.source_id=?", (source.source_id,))["payload"])
    profile = load_profile()
    profile = replace(profile, config=profile.config.model_copy(update={"backend": profile.config.backend.model_copy(update={"provider": "synthetic-stub", "model_id": "no-model-called", "revision": "fixture-v1"})}))
    repository = ExtractionRepository(pipeline.state, pipeline.artifacts)
    run = repository.enqueue_version(event["document_version_id"], profile, variant="EXT-B1-DIRECT")
    return pipeline, repository, profile, run


class ProviderDouble:
    def __init__(self, profile, *, mode="normal"):
        self.profile, self.mode = profile, mode
        self.posts, self.requests = [], []
        self.client = httpx.Client(base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(self.handle))
        self.backend = OpenRouterBackend(profile, client=self.client, api_key="sk-or-v1-fixture-secret")

    def handle(self, request):
        self.requests.append(request)
        config = self.profile.config.backend
        if request.method == "GET":
            if request.url.path.endswith("/key"):
                return httpx.Response(200, json={"data": {"limit_remaining": 1}})
            return httpx.Response(200, json={"data": {"id": config.model_id, "endpoints": [{"tag": config.provider, "provider_name": config.provider, "name": "Fixture | " + config.revision, "status": 0, "context_length": 1048576, "max_completion_tokens": 65536, "supported_parameters": ["tools", "reasoning", "structured_outputs", "response_format"], "pricing": {"prompt": "0.000000035", "completion": "0.0000001405"}}]}})
        body = json.loads(request.content)
        payload = json.loads(body["messages"][-1]["content"])
        self.posts.append(body)
        if self.mode == "timeout":
            raise httpx.ReadTimeout("timeout containing sk-or-v1-fixture-secret", request=request)
        if self.mode == "error_once" and len(self.posts) == 1:
            return httpx.Response(503, json={"error": {"message": "temporary"}, "usage": {"total_tokens": 0, "cost": 0}}, headers={"retry-after": "0"})
        if self.mode == "always_503":
            return httpx.Response(503, json={"error": {"message": "temporary"}, "usage": {"total_tokens": 0, "cost": 0}}, headers={"retry-after": "0"})
        check = body["response_format"]["json_schema"]["name"] == "support_check"
        output = self.check(payload) if check else self.draft(payload)
        finish, refusal = "stop", None
        if self.mode == "truncated" and not check:
            finish = "length"
        if self.mode == "refusal" and not check:
            refusal = "Cannot extract"
        content = "not-json" if self.mode == "invalid" and not check else json.dumps(output, ensure_ascii=False)
        usage = {} if self.mode == "missing_usage" else {"total_tokens": 999999999, "cost": 0.02} if self.mode == "expensive" else {"total_tokens": 100, "cost": 0.000001}
        return httpx.Response(200, json={"id": f"fixture-{len(self.posts)}", "model": config.model_id, "provider": config.provider, "usage": usage, "choices": [{"finish_reason": finish, "message": {"content": content, "refusal": refusal, "reasoning": "hidden reasoning containing sk-or-v1-fixture-secret"}}]})

    def draft(self, payload):
        segment = next((s for s in payload["segments"] if "😀" in s["text"] or "发热可能" in s["text"]), None)
        if segment is None or self.mode == "empty":
            return {"schema_version": "1.0", "mentions": [], "mention_links": [], "descriptions": [], "claims": [], "uncertainty_notes": [], "empty_reason": "NO_TARGET_RECORD"}
        vi = payload["language"] == "vi"
        source = {"quote": segment["text"], "block_id": segment["block_id"], "left_context": None, "right_context": None}
        surfaces = ["Bệnh", "sốt", "trẻ em"] if vi else ["发热", "头痛"]
        types = ["DISEASE_OR_SYNDROME", "SYMPTOM_OR_SIGN", "POPULATION"] if vi else ["SYMPTOM_OR_SIGN", "SYMPTOM_OR_SIGN"]
        mentions = [{"mention_id": f"mention_{index}", "source": {**source, "quote": surface}, "entity_type": entity_type, "language": payload["language"]} for index, (surface, entity_type) in enumerate(zip(surfaces, types))]
        qualifiers = [{"type": "POPULATION", "source": {**source, "quote": "trẻ em"}, "applies_to": "CLAIM"}] if vi else []
        claim = {"claim_id": "claim_1", "subject_mention_id": "mention_0", "object_mention_id": "mention_1", "predicate": "HAS_SYMPTOM" if vi else "ASSOCIATION", "polarity": "POSITIVE", "modality": "POSSIBLE", "statement_kind": "DESCRIPTIVE", "relation_surface": "gây" if vi else "伴随", "evidence": [{"source": source, "field_path": "predicate", "role": "RELATION_CUE", "stance": "SUPPORTS"}, {"source": source, "field_path": "modality", "role": "MODALITY_CUE", "stance": "SUPPORTS"}], "qualifiers": qualifiers, "attribution": "DOCUMENT_AUTHOR", "author_stance": "ASSERTS", "citation_refs": [], "uncertainty_notes": []}
        return {"schema_version": "1.0", "mentions": mentions, "mention_links": [], "descriptions": [], "claims": [claim], "uncertainty_notes": [], "empty_reason": None}

    def check(self, payload):
        ids = payload["record_ids"]
        evidence = [{"quote": s["text"], "block_id": s["block_id"], "left_context": None, "right_context": None} for s in payload["segments"]]
        return {"schema_version": "1.0", "unit_id": payload["unit_id"], "coverage_complete": self.mode != "coverage", "empty_supported": not ids, "verdicts": [{"record_id": item, "verdict": "UNSUPPORTED" if self.mode == "unsupported" else "SUPPORTED", "reason_code": "FIXTURE_SUPPORT", "evidence": evidence} for item in ids], "uncertainty_notes": []}
