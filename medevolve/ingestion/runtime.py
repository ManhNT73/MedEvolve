from __future__ import annotations

import json
import platform
import re
from datetime import datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urljoin

from pydantic import TypeAdapter, ValidationError

from .discovery import Discovery
from .models import (Action, AcquisitionDecision, AcquisitionManifest, AcquisitionPlan,
                     DocumentVersionCreated, Source, SourceAdapter, ToolObservation,
                     canonical, digest, uid, utcnow)
from .network import AcquisitionError, Budget, Fetcher, PolicyGuard, normalize_url, render
from .parsing import (chunks, content_hash, html_tree, node_text, normalize_blocks,
                      parse_document, parser_version, select, verify_locators)

TERMINAL = {"COMPLETED_SCOPE", "BUDGET_EXHAUSTED", "NO_PROGRESS", "REVIEW_REQUIRED", "FAILED"}
PATCH_FIELDS = {"body_selector", "title_selector", "listing_link_selector", "next_page_selector", "excluded_selectors", "metadata_selectors", "block_role_selectors", "json_body_pointer", "json_title_pointer", "xml_body_xpath", "render_wait_selector"}


class Pipeline:
    def __init__(self, state, artifacts, experiment, *, fetcher_factory=Fetcher, clock=utcnow):
        self.state, self.artifacts, self.experiment = state, artifacts, experiment
        self.fetcher_factory, self.clock = fetcher_factory, clock

    def register(self, source):
        value = canonical(source.model_dump()).decode()
        self.state.db.execute("INSERT INTO sources(source_id,config,config_hash) VALUES(?,?,?) ON CONFLICT(source_id) DO UPDATE SET config=excluded.config,config_hash=excluded.config_hash", (source.source_id, value, digest(source.model_dump())))

    def source(self, source_id):
        row = self.state.one("SELECT config FROM sources WHERE source_id=?", (source_id,))
        if not row:
            raise AcquisitionError("UNKNOWN_SOURCE")
        return Source.model_validate_json(row["config"])

    def adapter(self, source_id, adapter_id=None):
        if not adapter_id:
            source = self.state.one("SELECT active_adapter_id FROM sources WHERE source_id=?", (source_id,))
            adapter_id = source["active_adapter_id"]
        row = self.state.one("SELECT * FROM source_adapter_versions WHERE adapter_id=? AND source_id=?", (adapter_id, source_id))
        if not row:
            raise AcquisitionError("SOURCE_ONBOARDING_REQUIRED")
        return SourceAdapter.model_validate_json(row["config"]), row

    def propose(self, source_id, adapter, parent_id=None):
        if adapter.source_id != source_id:
            raise AcquisitionError("SOURCE_MISMATCH")
        existing = self.state.one("SELECT * FROM source_adapter_versions WHERE source_id=? AND version=?", (source_id, adapter.version))
        if existing:
            if existing["config_hash"] != digest(adapter.model_dump()):
                raise AcquisitionError("IMMUTABLE_ADAPTER_VERSION")
            return existing["adapter_id"]
        adapter_id = uid("adapter")
        self.state.db.execute("INSERT INTO source_adapter_versions VALUES(?,?,?,?,?,?,?,?,?)", (adapter_id, source_id, adapter.version, parent_id, canonical(adapter.model_dump()).decode(), digest(adapter.model_dump()), "PROPOSED", None, self.clock()))
        return adapter_id

    def test_adapter(self, candidate_id, fixture_set_id):
        candidate = self.state.one("SELECT * FROM source_adapter_versions WHERE adapter_id=?", (candidate_id,))
        if not candidate:
            raise AcquisitionError("UNKNOWN_ADAPTER")
        adapter = SourceAdapter.model_validate_json(candidate["config"])
        if fixture_set_id != adapter.source_id + "__" + adapter.template_id or not re.fullmatch(r"[A-Za-z0-9_-]+", fixture_set_id):
            raise AcquisitionError("PROTECTED_FIXTURE_DENIED")
        path = Path(self.experiment.gold_dir) / (fixture_set_id + ".json")
        if not path.is_file():
            raise AcquisitionError("INDEPENDENT_GOLD_REQUIRED")
        fixture_bytes = path.read_bytes()
        gold = json.loads(fixture_bytes)
        if not gold.get("independent") or not gold.get("annotator") or not gold.get("fixtures"):
            raise AcquisitionError("INDEPENDENT_GOLD_REQUIRED")
        if gold.get("source_id") != adapter.source_id or gold.get("template_id") != adapter.template_id:
            raise AcquisitionError("PROTECTED_FIXTURE_DENIED")
        existing_report = self.state.one("SELECT payload FROM adapter_test_reports WHERE candidate_id=? AND candidate_hash=? AND fixture_hash=? ORDER BY created_at DESC LIMIT 1", (candidate_id, candidate["config_hash"], digest(fixture_bytes)))
        if existing_report:
            return json.loads(existing_report["payload"])
        outcomes = []
        source = self.source(adapter.source_id)
        self.state.db.execute("UPDATE source_adapter_versions SET status='TESTING' WHERE adapter_id=?", (candidate_id,))
        for fixture in gold["fixtures"]:
            try:
                parsed = parse_document(self.artifacts.read(fixture["artifact_uri"]), fixture["artifact_uri"], fixture["mime"], fixture.get("headers", {}), adapter, fixture["language"])
                verify_locators(parsed, self.artifacts)
                checks = {
                    "gate": parsed.quality_report.gate_status == fixture["expected_gate"],
                    "text": parsed.text == fixture["expected_text"],
                    "title": parsed.title == fixture.get("expected_title"),
                    "tables": sum(b.table is not None for b in parsed.blocks) == fixture["expected_tables"],
                    "critical": all(quote in parsed.text for quote in fixture.get("critical_quotes", [])),
                    "block_types": [b.block_type for b in parsed.blocks] == fixture["expected_block_types"],
                    "metadata": all(parsed.metadata.get(k) == v for k, v in fixture.get("expected_metadata", {}).items()),
                }
                outcomes.append({"fixture_id": fixture["fixture_id"], "checks": checks, "passed": all(checks.values())})
            except (AcquisitionError, ValueError, OSError, KeyError) as exc:
                outcomes.append({"fixture_id": fixture["fixture_id"], "passed": False, "error": str(exc)})
        report_id = uid("report")
        passed = all(o["passed"] for o in outcomes) and adapter.quality_profile_approved
        report = {"report_id": report_id, "candidate_id": candidate_id, "candidate_hash": candidate["config_hash"], "fixture_hash": digest(fixture_bytes), "passed": passed, "outcomes": outcomes, "annotator": gold["annotator"]}
        with self.state.transaction():
            self.state.db.execute("INSERT INTO adapter_test_reports VALUES(?,?,?,?,?,?,?)", (report_id, candidate_id, candidate["config_hash"], digest(fixture_bytes), int(passed), canonical(report).decode(), self.clock()))
            self.state.db.execute("UPDATE source_adapter_versions SET status=?,report_id=? WHERE adapter_id=?", ("VALIDATED" if passed else "REJECTED", report_id, candidate_id))
        return report

    def activate(self, candidate_id, report_id, expected, actor="researcher"):
        with self.state.transaction():
            candidate = self.state.one("SELECT * FROM source_adapter_versions WHERE adapter_id=?", (candidate_id,))
            report = self.state.one("SELECT * FROM adapter_test_reports WHERE report_id=? AND candidate_id=?", (report_id, candidate_id))
            if not candidate or not report or not report["passed"] or report["candidate_hash"] != candidate["config_hash"] or candidate["status"] not in {"VALIDATED", "ACTIVE"}:
                raise AcquisitionError("RELEASE_GATE_FAILED")
            adapter = SourceAdapter.model_validate_json(candidate["config"])
            fixture = Path(self.experiment.gold_dir) / (adapter.source_id + "__" + adapter.template_id + ".json")
            if not fixture.is_file() or digest(fixture.read_bytes()) != report["fixture_hash"]:
                raise AcquisitionError("STALE_TEST_REPORT")
            source = self.source(candidate["source_id"])
            if not (source.policy.approved and source.policy.enabled and source.policy.allow_store):
                raise AcquisitionError("SOURCE_ONBOARDING_REQUIRED")
            if actor == "acquisition_controller" and (candidate["parent_id"] is None or not source.policy.auto_activate_repairs):
                raise AcquisitionError("REVIEW_REQUIRED")
            active_row = self.state.one("SELECT adapter_id FROM source_adapter_versions WHERE source_id=? AND status='ACTIVE' AND json_extract(config,'$.template_id')=?", (source.source_id, adapter.template_id))
            active = active_row["adapter_id"] if active_row else None
            if active == candidate_id:
                return candidate_id
            if active != expected:
                raise AcquisitionError("STALE_ADAPTER_VERSION")
            if active and active != candidate_id:
                self.state.db.execute("UPDATE source_adapter_versions SET status='RETIRED' WHERE adapter_id=?", (active,))
            primary = self.state.one("SELECT active_adapter_id FROM sources WHERE source_id=?", (source.source_id,))["active_adapter_id"]
            if primary is None or primary == active:
                self.state.db.execute("UPDATE sources SET active_adapter_id=? WHERE source_id=?", (candidate_id, source.source_id))
            self.state.db.execute("UPDATE source_adapter_versions SET status='ACTIVE' WHERE adapter_id=?", (candidate_id,))
            self.state.db.execute("INSERT OR REPLACE INTO source_memory VALUES(?,?,?,?)", (source.source_id, adapter.template_id, candidate["config_hash"], canonical({"adapter_id": candidate_id, "report_id": report_id, "source_policy_hash": digest(source.policy.model_dump())}).decode()))
            self.state.audit(actor, "ADAPTER_ACTIVATED", source.source_id, details={"candidate_id": candidate_id, "report_id": report_id, "previous": active})
            self.state.db.execute("UPDATE url_frontier SET status='PENDING',next_fetch_at=? WHERE source_id=? AND status='PARSE_REVIEW'", (self.clock(), source.source_id))
        return candidate_id

    def create_run(self, source_id, mode="incremental", variant="ACQ-B0", *, survey=False):
        source = self.source(source_id)
        if not survey and not (source.policy.approved and source.policy.enabled and source.policy.allow_store):
            raise AcquisitionError("SOURCE_ONBOARDING_REQUIRED")
        limits = self.experiment.limits.model_dump()
        for key, value in source.policy.limits.model_dump().items():
            # None = no cap on that side (max_new_versions); otherwise the stricter limit wins.
            limits[key] = value if limits[key] is None else limits[key] if value is None else min(limits[key], value)
        if variant != "ACQ-B0" and self.experiment.llm:
            limits["max_cost_usd"] = min(limits["max_cost_usd"], self.experiment.llm.max_cost_usd)
        config = {"source": source.model_dump(), "experiment": self.experiment.model_dump(), "effective_limits": limits}
        active = self.state.one("SELECT active_adapter_id FROM sources WHERE source_id=?", (source_id,))["active_adapter_id"]
        run_id, now = uid("run"), self.clock()
        deadline = (datetime.fromisoformat(now) + timedelta(seconds=limits["deadline_seconds"])).isoformat()
        checkpoint = {"discovery": {}, "observed_urls": [], "artifact_refs": [], "processed_frontier": [], "obligations": [], "no_progress": 0, "repair_counts": {}, "mode": mode}
        active_adapters = self.state.rows("SELECT adapter_id,config FROM source_adapter_versions WHERE source_id=? AND status='ACTIVE' ORDER BY created_at", (source_id,))
        checkpoint["adapter_ids"] = [row["adapter_id"] for row in active_adapters]
        if not survey:
            try:
                adapter, _ = self.adapter(source_id, active)
                channels = list(dict.fromkeys(pair for row in active_adapters for pair in self.channels(SourceAdapter.model_validate_json(row["config"])))) or self.channels(adapter)
            except AcquisitionError:
                channels = [("html_listing", source.base_url)]
            checkpoint["obligations"] = [channel + ":" + url for channel, url in channels]
            if mode == "refresh":
                checkpoint["obligations"] = []
            if mode in {"bootstrap", "archive", "incremental"}:
                # Archive continuation is inherited from the last matching run, not reset.
                previous = self.state.one("SELECT checkpoint FROM ingestion_runs WHERE source_id=? AND mode=? ORDER BY started_at DESC LIMIT 1", (source_id, mode))
                if previous:
                    checkpoint["discovery"] = json.loads(previous["checkpoint"]).get("discovery", {})
                    checkpoint["discovery"] = {k: v for k, v in checkpoint["discovery"].items() if v.get("pending")}
        self.state.db.execute("INSERT INTO ingestion_runs(run_id,source_id,mode,variant,status,config,config_hash,adapter_id,started_at,deadline,checkpoint) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (run_id, source_id, mode, variant, "OBSERVING", canonical(config).decode(), digest(config), active, now, deadline, canonical(checkpoint).decode()))
        return run_id

    def run_channels(self, run_id):
        run = self.run(run_id)
        ids = self.checkpoint(run_id).get("adapter_ids") or [run["adapter_id"]]
        return list(dict.fromkeys(pair for adapter_id in ids for pair in self.channels(self.adapter(run["source_id"], adapter_id)[0])))

    def select_adapter(self, run_id, url):
        run = self.run(run_id)
        candidates = [self.adapter(run["source_id"], adapter_id)[0] for adapter_id in self.checkpoint(run_id).get("adapter_ids", [])]
        matches = [(len(pattern), adapter) for adapter in candidates for pattern in adapter.article_url_patterns if re.search(pattern, url)]
        return max(matches, key=lambda pair: pair[0])[1] if matches else self.adapter(run["source_id"], run["adapter_id"])[0]

    @staticmethod
    def channels(adapter):
        channels = []
        for method, urls in (("api", adapter.seed_urls), ("rss", adapter.feed_urls), ("sitemap", adapter.sitemap_urls), ("html_listing", adapter.seed_urls)):
            if method in adapter.discovery_methods:
                channels.extend((method, url) for url in urls)
        return channels

    def run(self, run_id):
        row = self.state.one("SELECT * FROM ingestion_runs WHERE run_id=?", (run_id,))
        if not row:
            raise AcquisitionError("UNKNOWN_RUN")
        return row

    def checkpoint(self, run_id):
        return json.loads(self.run(run_id)["checkpoint"])

    def save_checkpoint(self, run_id, checkpoint):
        self.state.db.execute("UPDATE ingestion_runs SET checkpoint=? WHERE run_id=?", (canonical(checkpoint).decode(), run_id))

    def locked_source(self, run_id):
        run = self.run(run_id)
        snapshot = json.loads(run["config"])
        if digest(snapshot["experiment"]) != digest(self.experiment.model_dump()):
            raise AcquisitionError("EXPERIMENT_CONFIG_CHANGED")
        locked = Source.model_validate(snapshot["source"])
        current = self.source(run["source_id"])
        if digest(current.model_dump()) != digest(locked.model_dump()):
            raise AcquisitionError("SOURCE_POLICY_CHANGED")
        return locked

    def fetcher(self, run_id, *, survey=False):
        return self.fetcher_factory(self.state, self.artifacts, self.locked_source(run_id), run_id, survey=survey)

    def review(self, source_id, run_id, reason, refs):
        existing = self.state.one("SELECT task_id FROM acquisition_review_tasks WHERE source_id=? AND run_id=? AND reason=? AND status='OPEN'", (source_id, run_id, reason))
        if existing:
            return existing["task_id"]
        task_id = uid("review")
        with self.state.transaction():
            self.state.db.execute("INSERT INTO acquisition_review_tasks(task_id,source_id,run_id,reason,refs,created_at) VALUES(?,?,?,?,?,?)", (task_id, source_id, run_id, reason, canonical(refs).decode(), self.clock()))
            self.state.event("acquisition.review.requested", task_id, {"task_id": task_id, "source_id": source_id, "run_id": run_id, "reason": reason, "artifact_refs": refs})
        return task_id

    def survey(self, source_id):
        run_id = self.create_run(source_id, mode="survey", survey=True)
        fetcher = self.fetcher(run_id, survey=True)
        report = {"source_id": source_id, "run_id": run_id, "status": "ONBOARDING_REQUIRED", "observed_at": self.clock(), "templates": [], "discovery_candidates": [], "outbound_hosts": [], "artifact_refs": [], "notes": []}
        try:
            source = self.source(source_id)
            fetch = fetcher.fetch(source.base_url, discovery=True, conditional=False)
            report.update({"http_status": fetch["status"], "final_url": fetch["final_url"], "headers": json.loads(fetch["headers"]), "fetch_id": fetch["fetch_id"]})
            if fetch["raw_uri"]:
                report["artifact_refs"].append(fetch["raw_uri"])
            if fetch["status"] in {401, 403}:
                report["status"] = "ACCESS_BLOCKED"
            elif fetch["status"] == 200 and fetch["mime"] in {"text/html", "application/xhtml+xml"}:
                tree, encoding = html_tree(self.artifacts.read(fetch["raw_uri"]), json.loads(fetch["headers"]))
                from urllib.parse import urlsplit
                links = [{"node_id": digest([fetch["raw_uri"], tree.getroottree().getpath(n)])[:20], "path": tree.getroottree().getpath(n), "url": urljoin(fetch["final_url"], n.get("href")), "text": node_text(n)[:160]} for n in tree.xpath("//a[@href]")]
                report.update({"charset": encoding, "sample_links": links[:100], "outbound_hosts": sorted({urlsplit(n["url"]).hostname for n in links if urlsplit(n["url"]).hostname not in source.policy.allowed_hosts and urlsplit(n["url"]).hostname}), "templates": [{"kind": "listing_or_homepage", "article_nodes": len(tree.xpath("//article")), "tables": len(tree.xpath("//table")), "login_forms": len(tree.xpath('//input[@type="password"]')), "js_shell": bool(tree.xpath('//*[@id="app" or @id="__next" or @id="root"]'))}]})
                report["discovery_candidates"] = [urljoin(fetch["final_url"], n.get("href")) for n in tree.xpath('//link[@type="application/rss+xml" or @type="application/atom+xml"]') if n.get("href")]
                # A bounded sample of already observed same-host links is inspection,
                # not a crawl-scope or production adapter approval.
                candidates = []
                for link in links:
                    parts = urlsplit(link["url"])
                    if parts.hostname not in source.policy.allowed_hosts or len(link["text"]) < 10:
                        continue
                    if re.search(r"login|register|search|cart|privacy|policy|lien-he|gioi-thieu|dang-ky", parts.path, re.I):
                        continue
                    if len(parts.path.strip("/").split("/")) >= 2 or re.search(r"\.html?$", parts.path):
                        candidates.append(link)
                report["article_samples"] = []
                for link in candidates[:2]:
                    sample = {"url": link["url"], "observed_from": fetch["raw_uri"], "node_id": link["node_id"]}
                    try:
                        candidate_url = normalize_url(link["url"])
                        fetcher.guard.survey_urls.add(candidate_url)
                        sample_fetch = fetcher.fetch(candidate_url, discovery=True, conditional=False)
                        sample.update({"http_status": sample_fetch["status"], "fetch_id": sample_fetch["fetch_id"], "artifact_uri": sample_fetch["raw_uri"], "mime": sample_fetch["mime"]})
                        if sample_fetch["raw_uri"]:
                            report["artifact_refs"].append(sample_fetch["raw_uri"])
                        if sample_fetch["status"] == 200 and sample_fetch["mime"] in {"text/html", "application/xhtml+xml"}:
                            sample_tree, _ = html_tree(self.artifacts.read(sample_fetch["raw_uri"]), json.loads(sample_fetch["headers"]))
                            sample["selector_candidates"] = [{"selector": selector, "matches": len(nodes), "characters": len(node_text(nodes[0]))} for selector in ["article", "main", ".entry-content", ".article-content", ".detail-content", ".content-detail", ".mw-parser-output", "#mw-content-text", ".content"] if (nodes := select(sample_tree, selector))]
                            sample["h1_count"] = len(sample_tree.xpath("//h1"))
                            sample["table_count"] = len(sample_tree.xpath("//table"))
                    except (AcquisitionError, OSError, ValueError) as exc:
                        sample["error_code"] = getattr(exc, "code", type(exc).__name__)
                    report["article_samples"].append(sample)
                report["notes"] = ["Seed observation only; article templates, usage policy, independent fixtures and calibrated quality profile still require verification."]
            else:
                report["notes"].append(fetch["result_code"])
        except (AcquisitionError, OSError, ValueError) as exc:
            report["error"] = {"error_code": getattr(exc, "code", type(exc).__name__), "detail": str(exc), "retryable": getattr(exc, "retryable", False)}
        finally:
            fetcher.close()
        report_uri = self.artifacts.json(report)
        with self.state.transaction():
            self.state.db.execute("INSERT INTO surveys VALUES(?,?,?,?)", (uid("survey"), source_id, self.clock(), canonical({**report, "report_uri": report_uri}).decode()))
            self.state.db.execute("UPDATE ingestion_runs SET status=?,finished_at=?,result=? WHERE run_id=?", ("REVIEW_REQUIRED", self.clock(), canonical(report).decode(), run_id))
        return report

    def _observation(self, document_id, fetch, version_id, outcome):
        previous = self.state.one("SELECT observation_id FROM document_observations WHERE document_id=? AND fetch_id=?", (document_id, fetch["fetch_id"]))
        if previous:
            return previous["observation_id"]
        obs_id = uid("docobs")
        self.state.db.execute("INSERT INTO document_observations VALUES(?,?,?,?,?,?)", (obs_id, document_id, fetch["fetch_id"], version_id, fetch["fetched_at"], outcome))
        return obs_id

    def removal(self, source, fetch, document):
        if not document:
            return "REMOVAL_SUSPECTED"
        with self.state.transaction():
            self._observation(document["document_id"], fetch, document["current_version_id"], "REMOVAL_SUSPECTED")
            last_good = self.state.one("SELECT observed_at FROM document_observations WHERE document_id=? AND outcome!='REMOVAL_SUSPECTED' ORDER BY observed_at DESC LIMIT 1", (document["document_id"],))
            observations = self.state.rows("SELECT * FROM document_observations WHERE document_id=? AND outcome='REMOVAL_SUSPECTED' AND observed_at>? ORDER BY observed_at", (document["document_id"], last_good["observed_at"] if last_good else ""))
            spaced = []
            for obs in observations:
                if not spaced or (datetime.fromisoformat(obs["observed_at"]) - datetime.fromisoformat(spaced[-1]["observed_at"])).total_seconds() >= source.policy.removal_interval_seconds:
                    spaced.append(obs)
            if len(spaced) >= source.policy.removal_confirmations and not document["removed_at"]:
                self.state.db.execute("UPDATE documents SET removed_at=? WHERE document_id=?", (fetch["fetched_at"], document["document_id"]))
                self.state.event("document.source_removed", document["document_id"], {"source_id": source.source_id, "document_id": document["document_id"], "document_version_id": document["current_version_id"], "observation_ids": [o["observation_id"] for o in spaced], "observed_at": fetch["fetched_at"], "change_reason": "SOURCE_REMOVED"})
                return "SOURCE_REMOVED"
        return "REMOVAL_SUSPECTED"

    def process_fetch(self, run_id, fetch, adapter, *, component_artifacts=None, component_fetches=None):
        source = self.locked_source(run_id)
        document = self.state.one("SELECT * FROM documents WHERE source_id=? AND canonical_url=?", (source.source_id, fetch["requested_url"]))
        if fetch["status"] in {404, 410}:
            return self.removal(source, fetch, document)
        if fetch["status"] not in {200, 304}:
            raise AcquisitionError(fetch["result_code"])
        if not fetch["raw_uri"]:
            raise AcquisitionError("CACHE_BASELINE_MISSING")
        previous_text, old_version = None, None
        if document and document["current_version_id"]:
            old_version = self.state.one("SELECT * FROM document_versions WHERE document_version_id=?", (document["current_version_id"],))
            old_payload = json.loads(old_version["payload"])
            previous_text = self.artifacts.read(old_payload["normalized_text_uri"]).decode("utf-8")
        raw = self.artifacts.read(fetch["raw_uri"])
        parsed = parse_document(raw, fetch["raw_uri"], fetch["mime"], json.loads(fetch["headers"]), adapter, source.language, previous_text)
        if component_fetches:
            # Check regressions only against the combined article, not page one.
            parsed.quality_report.reasons = [r for r in parsed.quality_report.reasons if r != "PARSE_REGRESSION_SUSPECTED"]
            for component in component_fetches:
                part = parse_document(self.artifacts.read(component["raw_uri"]), component["raw_uri"], component["mime"], json.loads(component["headers"]), adapter, source.language)
                if part.title != parsed.title:
                    raise AcquisitionError("MULTIPAGE_IDENTITY_REVIEW")
                parsed.blocks.extend(part.blocks)
                parsed.outbound_references.extend(part.outbound_references)
                parsed.quality_report.reasons.extend(part.quality_report.reasons)
            parsed.text = normalize_blocks(parsed.blocks)
            if previous_text and len(parsed.text) / max(1, len(previous_text)) < adapter.min_previous_content_ratio:
                parsed.quality_report.reasons.append("PARSE_REGRESSION_SUSPECTED")
            parsed.quality_report.gate_status = "REVIEW" if parsed.quality_report.reasons else "PASS"
        if self.run(run_id)["mode"] in {"bootstrap", "archive"} and (source.bootstrap_since or source.bootstrap_until):
            published = parsed.metadata.get("published_at")
            if not isinstance(published, str) or not re.match(r"^\d{4}-\d{2}-\d{2}", published):
                parsed.quality_report.reasons.append("DATE_SCOPE_REVIEW")
                parsed.quality_report.gate_status = "REVIEW"
            elif (source.bootstrap_since and published[:10] < source.bootstrap_since[:10]) or (source.bootstrap_until and published[:10] > source.bootstrap_until[:10]):
                return "OUTSIDE_TIME_WINDOW"
        try:
            verify_locators(parsed, self.artifacts)
        except AcquisitionError as exc:
            parsed.quality_report.gate_status = "REVIEW"
            parsed.quality_report.reasons.append(exc.code)
        parsed_uri = self.artifacts.json(parsed.model_dump())
        if parsed.quality_report.gate_status != "PASS":
            self.review(source.source_id, run_id, ",".join(parsed.quality_report.reasons), [fetch["raw_uri"], parsed_uri])
            return parsed.quality_report.reasons[0] if parsed.quality_report.reasons else "PARSE_REVIEW"
        pversion, chash = parser_version(adapter), content_hash(parsed)
        document_id = document["document_id"] if document else uid("doc")
        historical = self.state.one("SELECT * FROM document_versions WHERE document_id=? AND content_hash=? AND parser_version=?", (document_id, chash, pversion))
        version_id = historical["document_version_id"] if historical else uid("dv")
        if historical:
            with self.state.transaction():
                outcome = "UNCHANGED" if document["current_version_id"] == version_id else "SOURCE_REVERT"
                obs_id = self._observation(document_id, fetch, version_id, outcome)
                if outcome == "SOURCE_REVERT":
                    self.state.db.execute("UPDATE documents SET current_version_id=?,removed_at=NULL WHERE document_id=?", (version_id, document_id))
                    self.state.event("document.current_version.changed", document_id, {"source_id": source.source_id, "document_id": document_id, "previous_document_version_id": document["current_version_id"], "document_version_id": version_id, "observation_id": obs_id, "observed_at": fetch["fetched_at"], "change_reason": outcome})
            return outcome
        text_uri = self.artifacts.put(parsed.text.encode("utf-8"))
        chunk_list = list(chunks(parsed, version_id, pversion))
        actions = self.state.rows("SELECT action_id,decision,observation FROM acquisition_actions WHERE run_id=? ORDER BY created_at", (run_id,))
        trace_uri = self.artifacts.json({"run_id": run_id, "actions": actions})
        manifest = AcquisitionManifest(document_version_id=version_id, source_id=source.source_id, source_config_hash=digest(source.model_dump()), adapter_hash=digest(adapter.model_dump()), parser_version=pversion, raw_hash=digest(raw), text_hash=digest(parsed.text), content_hash=chash, raw_object_uri=fetch["raw_uri"], parsed_blocks_uri=parsed_uri, normalized_text_uri=text_uri, component_artifacts=list(dict.fromkeys([fetch["raw_uri"], *(component_artifacts or []), *fetch.get("component_artifacts", []), *[f["raw_uri"] for f in (component_fetches or [])]])), quality_report=parsed.quality_report, agent_run_id=run_id, plan_revision=len(self.state.rows("SELECT plan_id FROM acquisition_plans WHERE run_id=?", (run_id,))), action_ids=[a["action_id"] for a in actions], agent_trace_uri=trace_uri, environment={"python": platform.python_version(), **{package: version(package) for package in ["httpx", "pydantic", "lxml", "trafilatura", "pdfplumber"]}})
        manifest_uri = self.artifacts.json(manifest.model_dump())
        event = DocumentVersionCreated(event_id=uid("evt"), source_id=source.source_id, document_id=document_id, document_version_id=version_id, language=parsed.language, canonical_url=fetch["requested_url"], content_hash=chash, parser_version=pversion, raw_object_uri=fetch["raw_uri"], normalized_text_uri=text_uri, parsed_blocks_uri=parsed_uri, acquisition_manifest_uri=manifest_uri, published_at=parsed.metadata.get("published_at"), updated_at_source=parsed.metadata.get("updated_at_source"), fetched_at=fetch["fetched_at"])
        # All artifacts are durable before the sole document/current/outbox commit.
        with self.state.transaction():
            self.state.db.execute("INSERT OR IGNORE INTO documents(document_id,source_id,canonical_url) VALUES(?,?,?)", (document_id, source.source_id, fetch["requested_url"]))
            self.state.db.execute("INSERT INTO document_versions VALUES(?,?,?,?,?,?,?,?)", (version_id, document_id, chash, pversion, manifest.text_hash, manifest_uri, canonical(event.model_dump()).decode(), self.clock()))
            for chunk in chunk_list:
                self.state.db.execute("INSERT INTO document_chunks VALUES(?,?,?,?,?,?)", (chunk.chunk_id, version_id, chunk.start_char, chunk.end_char, chunk.text_hash, canonical(chunk.model_dump()).decode()))
            self.state.db.execute("UPDATE documents SET current_version_id=?,removed_at=NULL WHERE document_id=?", (version_id, document_id))
            reason = "PARSER_REPROCESS" if old_version and old_version["parser_version"] != pversion else "SOURCE_CHANGE"
            self._observation(document_id, fetch, version_id, reason)
            self.state.event(event.event_type, version_id, event.model_dump(), event.event_id)
            for task in self.state.rows("SELECT task_id,refs FROM acquisition_review_tasks WHERE source_id=? AND status='OPEN'", (source.source_id,)):
                if set(manifest.component_artifacts) & set(json.loads(task["refs"])):
                    self.state.db.execute("UPDATE acquisition_review_tasks SET status='RESOLVED',resolution='Validated reprocess passed quality and locator gates' WHERE task_id=?", (task["task_id"],))
            if old_version:
                self.state.event("document.version.superseded", document_id, {"source_id": source.source_id, "document_id": document_id, "previous_document_version_id": old_version["document_version_id"], "document_version_id": version_id, "change_reason": reason})
            duplicates = self.state.rows("SELECT DISTINCT document_id FROM document_versions WHERE content_hash=? AND document_id!=?", (chash, document_id))
            for other in duplicates:
                self.state.db.execute("INSERT OR IGNORE INTO document_relations VALUES(?,?,?)", (document_id, other["document_id"], "EXACT_COPY_CANDIDATE"))
            parent = self.state.one("SELECT d.document_id FROM url_frontier f JOIN documents d ON d.canonical_url=f.discovered_from AND d.source_id=f.source_id WHERE f.source_id=? AND f.normalized_url=? AND f.url_role='ATTACHMENT'", (source.source_id, fetch["requested_url"]))
            if parent:
                self.state.db.execute("INSERT OR IGNORE INTO document_relations VALUES(?,?,?)", (document_id, parent["document_id"], "ATTACHMENT_OF"))
        if adapter.allow_pdf:
            fetcher = self.fetcher(run_id)
            try:
                discovery = Discovery(self.state, self.artifacts, fetcher, source, adapter)
                for reference in parsed.outbound_references:
                    if re.search(r"\.pdf(?:\?|$)", reference, re.I):
                        discovery.enqueue(reference, fetch["requested_url"], "attachment", "ATTACHMENT")
            finally:
                fetcher.close()
        return "VERSION_CREATED"

    def article_pages(self, fetcher, first, adapter):
        parts, visited, current = [], {first["final_url"]}, first
        while adapter.next_article_selector and current["status"] in {200, 304} and current["mime"] in {"text/html", "application/xhtml+xml"}:
            tree, _ = html_tree(self.artifacts.read(current["raw_uri"]), json.loads(current["headers"]))
            nodes = select(tree, adapter.next_article_selector)
            if not nodes:
                break
            if len(nodes) != 1 or not nodes[0].get("href"):
                raise AcquisitionError("MULTIPAGE_IDENTITY_REVIEW")
            url = normalize_url(urljoin(current["final_url"], nodes[0].get("href")), adapter.drop_query_keys)
            if url in visited:
                raise AcquisitionError("CRAWL_TRAP")
            if len(visited) >= adapter.max_article_pages:
                raise AcquisitionError("ARTICLE_PAGE_LIMIT")
            current = fetcher.fetch(url)
            if current["status"] not in {200, 304}:
                raise AcquisitionError("PARTIAL_CONTENT")
            parts.append(current)
            visited.add(url)
        return parts

    def due_frontier(self, run_id, limit=100):
        run = self.run(run_id)
        checkpoint = self.checkpoint(run_id)
        rows = self.state.rows("SELECT * FROM url_frontier WHERE source_id=? AND next_fetch_at<=? AND status NOT IN ('OUT_OF_SCOPE','CRAWL_TRAP','ACCESS_BLOCKED') ORDER BY priority DESC,next_fetch_at,first_seen_at", (run["source_id"], self.clock()))
        # The run's locked policy decides what is due: URLs discovered under an earlier, wider scope stay in
        # the frontier (history) but are not fetched while they are outside it.
        guard = PolicyGuard(self.locked_source(run_id))
        return [r for r in rows if r["frontier_id"] not in checkpoint["processed_frontier"]
                and guard.in_scope(r["normalized_url"], discovery=r["url_role"] in {"LISTING", "DISCOVERY_ENDPOINT"})][:limit]

    def batch(self, run_id, maximum):
        run = self.run(run_id)
        source = self.locked_source(run_id)
        adapter, _ = self.adapter(source.source_id, run["adapter_id"])
        fetcher = self.fetcher(run_id)
        outcomes, artifacts = [], []
        quota = json.loads(run["config"])["effective_limits"].get("max_new_versions")
        quota_reached = False
        try:
            for frontier in self.due_frontier(run_id, maximum):
                if quota is not None and self.checkpoint(run_id).get("versions_created", 0) >= quota:
                    break
                adapter = self.select_adapter(run_id, frontier["normalized_url"])
                retry_delay = 3600
                self.state.db.execute("UPDATE url_frontier SET status='FETCHING',claimed_run_id=?,attempt_no=attempt_no+1 WHERE frontier_id=?", (run_id, frontier["frontier_id"]))
                checkpoint = self.checkpoint(run_id)
                # A completed fetch survives process death before parsing/commit.
                pending_fetch = checkpoint.get("pending_fetches", {}).get(frontier["frontier_id"])
                try:
                    fetch = self.state.one("SELECT * FROM source_fetches WHERE fetch_id=?", (pending_fetch,)) if pending_fetch else None
                    if not fetch:
                        fetch = fetcher.fetch(frontier["normalized_url"])
                        checkpoint.setdefault("pending_fetches", {})[frontier["frontier_id"]] = fetch["fetch_id"]
                        self.save_checkpoint(run_id, checkpoint)
                    if fetch["raw_uri"]:
                        artifacts.append(fetch["raw_uri"])
                    if frontier["url_role"] in {"LISTING", "DISCOVERY_ENDPOINT"}:
                        outcome = "NOT_ARTICLE"
                    elif adapter.render_mode == "required" and fetch["status"] in {200, 304}:
                        rendered = render(fetcher, fetch, adapter)
                        artifacts.append(rendered["raw_uri"])
                        outcome = self.process_fetch(run_id, rendered, adapter, component_artifacts=[fetch["raw_uri"]])
                    else:
                        parts = self.article_pages(fetcher, fetch, adapter)
                        outcome = self.process_fetch(run_id, fetch, adapter, component_fetches=parts)
                    if outcome in {"JS_SHELL_WITHOUT_BODY", "EMPTY_BODY"} and adapter.render_mode != "none" and adapter.render_wait_selector:
                        rendered = render(fetcher, fetch, adapter)
                        artifacts.append(rendered["raw_uri"])
                        outcome = self.process_fetch(run_id, rendered, adapter, component_artifacts=[fetch["raw_uri"]])
                    status = "DONE" if outcome in {"VERSION_CREATED", "UNCHANGED", "SOURCE_REVERT", "OUTSIDE_TIME_WINDOW"} else "PARSE_REVIEW"
                    if outcome in {"REMOVAL_SUSPECTED", "SOURCE_REMOVED"}:
                        status = "DONE"
                except AcquisitionError as exc:
                    if exc.code == "BUDGET_EXHAUSTED":
                        self.state.db.execute("UPDATE url_frontier SET status='PENDING',claimed_run_id=NULL WHERE frontier_id=?", (frontier["frontier_id"],))
                        raise
                    outcome = exc.code
                    retry_delay = max(retry_delay, exc.details.get("retry_after_seconds", 0))
                    status = "RETRY_WAIT" if exc.retryable else "ACCESS_BLOCKED" if outcome in {"ACCESS_BLOCKED", "ROBOTS_DENIED"} else "PARSE_REVIEW"
                    self.review(source.source_id, run_id, outcome, artifacts[-2:])
                next_at = (datetime.fromisoformat(self.clock()) + timedelta(seconds=source.policy.revisit_interval_seconds if status == "DONE" else retry_delay)).isoformat()
                self.state.db.execute("UPDATE url_frontier SET status=?,result_code=?,next_fetch_at=?,claimed_run_id=NULL WHERE frontier_id=?", (status, outcome, next_at, frontier["frontier_id"]))
                checkpoint = self.checkpoint(run_id)
                checkpoint["processed_frontier"].append(frontier["frontier_id"])
                checkpoint.get("pending_fetches", {}).pop(frontier["frontier_id"], None)
                if outcome == "VERSION_CREATED":
                    checkpoint["versions_created"] = checkpoint.get("versions_created", 0) + 1
                self.save_checkpoint(run_id, checkpoint)
                outcomes.append({"frontier_id": frontier["frontier_id"], "url": frontier["normalized_url"], "result_code": outcome})
            # Quota reached with due URLs left: the run must stop (they wait for a later run). If nothing is
            # left, the run finishes normally (STOP_RUN COMPLETED_SCOPE is verified as usual).
            if quota is not None and self.checkpoint(run_id).get("versions_created", 0) >= quota and self.due_frontier(run_id, 1):
                quota_reached = True
        finally:
            fetcher.close()
        result = {"outcomes": outcomes, "artifact_refs": artifacts, "processed": len(outcomes), "accepted": sum(o["result_code"] in {"VERSION_CREATED", "UNCHANGED", "SOURCE_REVERT"} for o in outcomes)}
        if quota_reached:
            # The run's document quota is a budget: the run ends, due URLs wait for a later run.
            result.update({"error_code": "DOCUMENT_QUOTA_REACHED", "max_new_versions": quota, "verified_terminal_status": "BUDGET_EXHAUSTED"})
        return result

    def observe(self, run_id):
        run = self.run(run_id)
        checkpoint = self.checkpoint(run_id)
        actions = self.state.rows("SELECT action_id,observation FROM acquisition_actions WHERE run_id=? AND observation IS NOT NULL ORDER BY created_at DESC LIMIT 3", (run_id,))
        source = self.locked_source(run_id)
        memory = self.state.rows("SELECT template_id,config_hash,payload FROM source_memory WHERE source_id=?", (source.source_id,))
        memory = [entry for entry in memory if json.loads(entry["payload"]).get("source_policy_hash") == digest(source.policy.model_dump())]
        return {"run_id": run_id, "source": source.model_dump(), "mode": run["mode"], "status": run["status"], "policy_hash": digest(source.policy.model_dump()), "adapter_id": run["adapter_id"], "obligations": checkpoint["obligations"], "due_frontier": self.due_frontier(run_id), "budget": json.loads(run["budget"]), "deadline": run["deadline"], "recent_observations": [json.loads(a["observation"]) for a in actions], "source_memory": memory, "verified_artifact_refs": checkpoint["artifact_refs"], "observed_urls": checkpoint["observed_urls"], "reviews": self.state.rows("SELECT task_id,reason,refs FROM acquisition_review_tasks WHERE run_id=? AND status='OPEN'", (run_id,))}

    def is_observed_url(self, source, checkpoint, url):
        # Feed/API/sitemap discovery persists URLs in the frontier; HTML inspection
        # records links in the checkpoint. Both are evidence, scoped to this source.
        # Fetcher still enforces policy, robots, redirects, DNS and request limits.
        return url in [source.base_url, *source.policy.discovery_urls, *checkpoint["observed_urls"]] or self.state.one(
            "SELECT frontier_id FROM url_frontier WHERE source_id=? AND normalized_url=?",
            (source.source_id, url),
        ) is not None

    def execute(self, decision: AcquisitionDecision):
        run_id = decision.agent_run_id
        run, source = self.run(run_id), self.locked_source(run_id)
        action_id = "action_" + digest([run_id, decision.decision_id])[:24]
        previous = self.state.one("SELECT * FROM acquisition_actions WHERE action_id=?", (action_id,))
        if previous and json.loads(previous["decision"]) != decision.model_dump():
            raise AcquisitionError("DECISION_REPLAY_MISMATCH")
        if previous and previous["observation"]:
            return ToolObservation.model_validate_json(previous["observation"])
        before = self.artifacts.json(self.observe(run_id))
        self.state.db.execute("INSERT OR IGNORE INTO acquisition_actions VALUES(?,?,?,?,?,?,?)", (action_id, run_id, decision.decision_id, canonical(decision.model_dump()).decode(), "EXECUTING", None, self.clock()))
        result, refs, code = {}, [], "OK"
        try:
            Budget(self.state, run_id).reserve()
            known_observations = {json.loads(a["observation"])["observation_id"] for a in self.state.rows("SELECT observation FROM acquisition_actions WHERE run_id=? AND observation IS NOT NULL", (run_id,))}
            if not set(decision.observation_ids).issubset(known_observations):
                raise AcquisitionError("INVALID_OBSERVATION_REF")
            action = decision.action
            checkpoint = self.checkpoint(run_id)
            if action.action == "INSPECT_SOURCE":
                if action.artifact_uri:
                    if action.artifact_uri not in checkpoint["artifact_refs"]:
                        raise AcquisitionError("UNOBSERVED_ARTIFACT")
                    uri = action.artifact_uri
                    raw = self.artifacts.read(uri)
                    headers = {"content-type": "text/html; charset=utf-8"}
                    base_url = source.base_url
                else:
                    url = action.url or source.base_url
                    if not self.is_observed_url(source, checkpoint, url):
                        raise AcquisitionError("UNOBSERVED_URL")
                    fetcher = self.fetcher(run_id)
                    try:
                        fetch = fetcher.fetch(url, discovery=True)
                    finally:
                        fetcher.close()
                    if fetch["status"] not in {200, 304}:
                        raise AcquisitionError(fetch["result_code"])
                    uri, headers, base_url = fetch["raw_uri"], json.loads(fetch["headers"]), fetch["final_url"]
                    raw = self.artifacts.read(uri)
                tree, _ = html_tree(raw, headers)
                nodes = select(tree, action.selector) if action.selector else [tree]
                refs.append(uri)
                links = [{"url": urljoin(base_url, n.get("href")), "node_id": digest([uri, tree.getroottree().getpath(n)])[:20], "path": tree.getroottree().getpath(n), "text": node_text(n)[:160]} for n in tree.xpath("//a[@href]")]
                result = {"links": links[:100], "subtrees": [etree_string(n)[:12000] for n in nodes[:5]], "artifact_uri": uri}
                checkpoint["observed_urls"] = sorted(set(checkpoint["observed_urls"] + [n["url"] for n in links]))
                self.save_checkpoint(run_id, checkpoint)
            elif action.action == "DISCOVER_URLS":
                if not self.is_observed_url(source, checkpoint, action.endpoint):
                    raise AcquisitionError("UNOBSERVED_URL")
                adapter, _ = self.adapter(source.source_id, run["adapter_id"])
                fetcher = self.fetcher(run_id)
                try:
                    key = action.channel + ":" + action.endpoint
                    result = Discovery(self.state, self.artifacts, fetcher, source, adapter).discover(action.channel, action.endpoint, checkpoint["discovery"].get(key))
                    checkpoint = self.checkpoint(run_id)
                    if result["complete"]:
                        checkpoint["obligations"] = [k for k in checkpoint["obligations"] if k != key]
                    self.save_checkpoint(run_id, checkpoint)
                    refs += [r["raw_uri"] for fid in result["fetch_ids"] if (r := self.state.one("SELECT raw_uri FROM source_fetches WHERE fetch_id=?", (fid,))) and r["raw_uri"]]
                finally:
                    fetcher.close()
            elif action.action == "RUN_BATCH":
                result = self.batch(run_id, action.max_documents)
                refs += result.pop("artifact_refs")
            elif action.action == "RENDER_SAMPLE":
                fetch = self.state.one("SELECT * FROM source_fetches WHERE fetch_id=? AND run_id=?", (action.fetch_id, run_id))
                if not fetch:
                    raise AcquisitionError("UNOBSERVED_FETCH")
                adapter, _ = self.adapter(source.source_id, run["adapter_id"])
                fetcher = self.fetcher(run_id)
                try:
                    rendered = render(fetcher, fetch, adapter)
                finally:
                    fetcher.close()
                refs += [fetch["raw_uri"], rendered["raw_uri"]]
                result = {"fetch_id": rendered["fetch_id"], "original_fetch_id": fetch["fetch_id"], "rendered": True}
            elif action.action == "PROPOSE_ADAPTER":
                if not decision.observation_ids or not set(action.patch).issubset(PATCH_FIELDS):
                    raise AcquisitionError("POLICY_DENIED")
                if action.base_version != run["adapter_id"]:
                    raise AcquisitionError("STALE_ADAPTER_VERSION")
                if action.base_version:
                    adapter, parent = self.adapter(source.source_id, action.base_version)
                else:
                    adapter, parent = SourceAdapter(source_id=source.source_id, seed_urls=[source.base_url]), None
                issue = adapter.template_id
                attempts = checkpoint["repair_counts"].get(issue, 0)
                limit = json.loads(run["config"])["effective_limits"]["max_repairs"]
                if attempts >= limit:
                    raise AcquisitionError("REPAIR_LIMIT")
                for key in {"body_selector", "title_selector", "listing_link_selector", "next_page_selector", "render_wait_selector"} & action.patch.keys():
                    selector = action.patch[key]
                    if selector:
                        select(html_tree(b"<html><body></body></html>", {})[0], selector)
                candidate_config = adapter.model_dump() | action.patch | {"version": "candidate-" + digest([action_id, action.patch])[:12]}
                result = {"candidate_id": self.propose(source.source_id, SourceAdapter.model_validate(candidate_config), action.base_version)}
                checkpoint["repair_counts"][issue] = attempts + 1
                self.save_checkpoint(run_id, checkpoint)
            elif action.action == "TEST_ADAPTER":
                candidate = self.state.one("SELECT source_id FROM source_adapter_versions WHERE adapter_id=?", (action.candidate_id,))
                if not candidate or candidate["source_id"] != source.source_id:
                    raise AcquisitionError("POLICY_DENIED")
                result = self.test_adapter(action.candidate_id, action.fixture_set_id)
            elif action.action == "ACTIVATE_ADAPTER":
                candidate = self.state.one("SELECT source_id FROM source_adapter_versions WHERE adapter_id=?", (action.candidate_id,))
                if not candidate or candidate["source_id"] != source.source_id:
                    raise AcquisitionError("POLICY_DENIED")
                self.activate(action.candidate_id, action.report_id, action.expected_active_version, "acquisition_controller")
                new_adapter, _ = self.adapter(source.source_id, action.candidate_id)
                current_adapter, _ = self.adapter(source.source_id, run["adapter_id"])
                if new_adapter.template_id == current_adapter.template_id:
                    self.state.db.execute("UPDATE ingestion_runs SET adapter_id=? WHERE run_id=?", (action.candidate_id, run_id))
                checkpoint["adapter_ids"] = [aid for aid in checkpoint.get("adapter_ids", []) if self.adapter(source.source_id, aid)[0].template_id != new_adapter.template_id] + [action.candidate_id]
                checkpoint["processed_frontier"] = [fid for fid in checkpoint["processed_frontier"] if self.state.one("SELECT status FROM url_frontier WHERE frontier_id=?", (fid,))["status"] != "PENDING"]
                self.save_checkpoint(run_id, checkpoint)
                result = {"active_adapter_id": action.candidate_id}
            elif action.action == "REPRIORITIZE":
                for priority, frontier_id in enumerate(reversed(action.frontier_ids)):
                    row = self.state.one("SELECT source_id FROM url_frontier WHERE frontier_id=?", (frontier_id,))
                    if not row or row["source_id"] != source.source_id:
                        raise AcquisitionError("POLICY_DENIED")
                for priority, frontier_id in enumerate(reversed(action.frontier_ids)):
                    self.state.db.execute("UPDATE url_frontier SET priority=? WHERE frontier_id=?", (priority, frontier_id))
                result = {"reprioritized": len(action.frontier_ids)}
            elif action.action == "REQUEST_REVIEW":
                if not set(action.artifact_refs).issubset(set(checkpoint["artifact_refs"])):
                    raise AcquisitionError("UNOBSERVED_ARTIFACT")
                result = {"task_id": self.review(source.source_id, run_id, action.reason, action.artifact_refs)}
            elif action.action == "STOP_RUN":
                observed = self.observe(run_id)
                if action.status == "COMPLETED_SCOPE" and (observed["obligations"] or observed["due_frontier"] or observed["reviews"]):
                    raise AcquisitionError("FALSE_COMPLETION")
                result = {"verified_terminal_status": action.status}
            checkpoint = self.checkpoint(run_id)
            checkpoint["artifact_refs"] = sorted(set(checkpoint["artifact_refs"] + [r for r in refs if r]))
            self.save_checkpoint(run_id, checkpoint)
        except (AcquisitionError, ValidationError, ValueError, OSError) as exc:
            code = getattr(exc, "code", "INVALID_ACTION")
            result = {"error_code": code, "retryable": getattr(exc, "retryable", False), "details": getattr(exc, "details", {})}
            if code == "BUDGET_EXHAUSTED":
                result["verified_terminal_status"] = "BUDGET_EXHAUSTED"
        after = self.artifacts.json(self.observe(run_id))
        observation = ToolObservation(observation_id=uid("obs"), action_id=action_id, before_state_ref=before, after_state_ref=after, artifact_refs=refs, result_code=code, measured_changes=result, budget_used=Budget(self.state, run_id).snapshot())
        with self.state.transaction():
            self.state.db.execute("UPDATE acquisition_actions SET status='DONE',observation=? WHERE action_id=?", (canonical(observation.model_dump()).decode(), action_id))
            self.state.event("acquisition.observation.created", action_id, {"run_id": run_id, "observation_id": observation.observation_id, "action_id": action_id})
            self.state.audit("acquisition_controller" if run["variant"] != "ACQ-B0" else "baseline", code, source.source_id, run_id, {"action_id": action_id, "action": decision.action.action})
        return observation

    def finish(self, run_id, status, details=None):
        self.state.db.execute("UPDATE ingestion_runs SET status=?,finished_at=?,result=? WHERE run_id=?", (status, self.clock(), canonical(details or {}).decode(), run_id))
        if status == "COMPLETED_SCOPE":
            self.state.db.execute("UPDATE sources SET last_success_at=? WHERE source_id=?", (self.clock(), self.run(run_id)["source_id"]))
        return self.run(run_id)

    def baseline(self, run_id):
        run = self.run(run_id)
        if run["status"] in TERMINAL:
            return run
        source = self.locked_source(run_id)
        try:
            adapter, _ = self.adapter(source.source_id, run["adapter_id"])
            if not self.state.one("SELECT plan_id FROM acquisition_plans WHERE run_id=?", (run_id,)):
                plan = AcquisitionPlan(plan_id=uid("plan"), agent_run_id=run_id, plan_revision=1, source_policy_hash=digest(source.policy.model_dump()), objective=f"{run['mode']} within configured source scope", discovery_channels=[c for c, _ in self.channels(adapter)], completion_checks=["discovery exhausted", "due frontier resolved", "no unresolved reviews"])
                self.state.db.execute("INSERT INTO acquisition_plans VALUES(?,?,?,?)", (plan.plan_id, run_id, 1, canonical(plan.model_dump()).decode()))
            for channel, endpoint in self.run_channels(run_id):
                if channel + ":" + endpoint not in self.checkpoint(run_id)["obligations"]:
                    continue
                decision = self.make_decision(run_id, {"action": "DISCOVER_URLS", "channel": channel, "endpoint": endpoint}, identity="discovery:" + channel + endpoint)
                obs = self.execute(decision)
                if obs.result_code == "BUDGET_EXHAUSTED":
                    return self.finish(run_id, "BUDGET_EXHAUSTED")
                if obs.result_code != "OK":
                    self.review(source.source_id, run_id, obs.result_code, obs.artifact_refs)
            while self.due_frontier(run_id):
                count = len(self.checkpoint(run_id)["processed_frontier"])
                decision = self.make_decision(run_id, {"action": "RUN_BATCH", "max_documents": 10}, identity="batch:" + str(count))
                obs = self.execute(decision)
                if obs.result_code == "BUDGET_EXHAUSTED":
                    return self.finish(run_id, "BUDGET_EXHAUSTED")
                if obs.result_code != "OK":
                    return self.finish(run_id, "FAILED", obs.measured_changes)
                if terminal := obs.measured_changes.get("verified_terminal_status"):  # e.g. DOCUMENT_QUOTA_REACHED
                    return self.finish(run_id, terminal, {"error_code": obs.measured_changes.get("error_code")})
            observed = self.observe(run_id)
            status = "REVIEW_REQUIRED" if observed["reviews"] or observed["obligations"] else "COMPLETED_SCOPE"
            return self.finish(run_id, status)
        except AcquisitionError as exc:
            self.review(source.source_id, run_id, exc.code, [])
            return self.finish(run_id, "BUDGET_EXHAUSTED" if exc.code == "BUDGET_EXHAUSTED" else "REVIEW_REQUIRED", {"error_code": exc.code})

    def make_decision(self, run_id, action, identity=None):
        decision_id = "dec_" + digest([run_id, identity])[:24] if identity else uid("dec")
        stored = self.state.one("SELECT decision FROM acquisition_actions WHERE run_id=? AND decision_id=?", (run_id, decision_id))
        if stored:
            saved = AcquisitionDecision.model_validate_json(stored["decision"])
            if saved.action.model_dump() != TypeAdapter(Action).validate_python(action).model_dump():
                raise AcquisitionError("DECISION_REPLAY_MISMATCH")
            return saved
        observations = self.state.rows("SELECT observation FROM acquisition_actions WHERE run_id=? AND observation IS NOT NULL ORDER BY created_at DESC LIMIT 1", (run_id,))
        return AcquisitionDecision(agent_run_id=run_id, decision_id=decision_id, plan_revision=1, observation_ids=[json.loads(r["observation"])["observation_id"] for r in observations], action=TypeAdapter(Action).validate_python(action), reason_code="BASELINE", decision_summary="Execute deterministic research baseline.", expected_postcondition="Measured tool result")


def etree_string(node):
    from lxml import etree
    return etree.tostring(node, encoding="unicode")
