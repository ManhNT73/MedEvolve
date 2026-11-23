"""Acquire a few real ZH pages through the Module 1 fetcher (robots, policy, budget).

Operator-approved pilot only: the user accepted unverified usage rights, and the
adapter below is NOT a reviewed/released adapter (no annotator gold). Pages are
recorded with the real HTTP fetch row and parsed by the same M1 gates.
Usage: python evaluation/extraction/acquire_zh_real.py
"""
import json
import sys
from urllib.parse import quote

from medevolve.ingestion.config import load_experiment
from medevolve.ingestion.models import Source, SourceAdapter
from medevolve.ingestion.runtime import Pipeline
from medevolve.ingestion.storage import ArtifactStore, State

SOURCE_ID = "a_hospital_zh"
TITLES = ["糖尿病", "癣", "肾上腺皮质功能减退症"]
BASE = "https://www.a-hospital.com/w/"

source = Source(source_id=SOURCE_ID, name="A+医学百科 (a-hospital.com)", base_url=BASE, language="zh", policy={
    "allowed_hosts": ["www.a-hospital.com"], "allowed_paths": ["/w/"], "approved": True, "enabled": True,
    "allow_store": True, "allow_provider": True, "respect_robots": True, "min_delay_seconds": 3, "max_attempts": 1, "timeout_seconds": 20.0,
    "limits": {"max_requests": 12, "max_rendered_pages": 0, "max_cost_usd": 0.0},
    "license_policy": "USER_OVERRIDE_UNVERIFIED: user accepted pilot use without rights verification; site robots Content-Signal: search=yes, ai-train=no, use=reference. Not for training or redistribution."})
adapter = SourceAdapter(source_id=SOURCE_ID, template_id="mediawiki-article", version="module2-real-zh-unreviewed", document_type="disease_entry",
    seed_urls=[], article_url_patterns=[r"^https://www\.a-hospital\.com/w/.+$"], title_selector="#firstHeading", body_selector="#bodyContent",
    excluded_selectors=["#toc", "#siteSub", "#contentSub", "#jump-to-nav", "#catlinks", "#fromlink", "#RSSMainBody", "table.nav", "table.navbox", "table.msg-table", ".thumb", ".bdsharebuttonbox", ".visualClear", ".printfooter", ".noprint", ".mw-editsection", "script", "style"],
    fallback_extractor=False, quality_profile_approved=True, min_body_chars=200)


def main():
    config = load_experiment("configs/experiment.yaml")
    state, artifacts = State(config.state_db), ArtifactStore(config.artifact_root)
    pipeline = Pipeline(state, artifacts, config)
    pipeline.register(source)
    run_id = pipeline.create_run(SOURCE_ID, mode="refresh")
    fetcher, events = pipeline.fetcher(run_id), []
    try:
        for title in TITLES:
            url = BASE + quote(title)
            fetch = fetcher.fetch(url, conditional=False)
            outcome = pipeline.process_fetch(run_id, fetch, adapter)
            events.append({"title": title, "url": url, "status": fetch["status"], "result": fetch["result_code"], "outcome": outcome})
            print(events[-1], flush=True)
    finally:
        fetcher.close()
    pipeline.finish(run_id, "COMPLETED_SCOPE" if all(e["outcome"] == "VERSION_CREATED" for e in events) else "REVIEW_REQUIRED", {"origin": "REAL_FETCH_UNREVIEWED_ADAPTER", "events": events})
    print(json.dumps({"run_id": run_id, "events": events}, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
