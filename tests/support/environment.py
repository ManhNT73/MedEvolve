"""Resettable local research environment, independent expected content and trials.

Private-network access is injected only into this in-process fixture harness.
Neither YAML nor model output can enable it for ordinary acquisition.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from medevolve.ingestion.models import Source, SourceAdapter, SourcePolicy, canonical
from medevolve.ingestion.network import Fetcher, PolicyGuard
from medevolve.ingestion.storage import atomic_json

VI_PARAGRAPH = "😀 Bệnh có thể gây sốt ở trẻ em. Người bệnh cần được theo dõi và đánh giá các dấu hiệu bất thường. Không tự ý thay đổi liều thuốc."
ZH_PARAGRAPH = "发热可能伴随头痛和乏力。应记录症状持续时间，并由医生结合具体情况评估。本文描述来源中的健康知识，不替代临床诊断，也不自动证明因果关系。"


def article(language="vi", revision=1, banner="A", drift=False):
    heading, title, paragraph = ("Triệu chứng", "Bệnh và triệu chứng", VI_PARAGRAPH) if language == "vi" else ("症状", "健康知识", ZH_PARAGRAPH)
    if revision == 2:
        paragraph += " Nội dung được cập nhật." if language == "vi" else "内容已更新。"
    body = f'<h2>{heading}</h2><p>{paragraph}</p><table><tr><th>Chỉ số</th><th>Đơn vị</th></tr><tr><td>≥ 5</td><td>µg/mL</td></tr></table>'
    tag = 'div class="new-body"' if drift else "article"
    end = "div" if drift else "article"
    return f'<!doctype html><html lang="{language}"><head><meta charset="utf-8"><title>{title}</title></head><body><nav>{banner}</nav><h1>{title}</h1><{tag}>{body}</{end}></body></html>'


def expected(language="vi", revision=1):
    heading, paragraph = ("Triệu chứng", VI_PARAGRAPH) if language == "vi" else ("症状", ZH_PARAGRAPH)
    if revision == 2:
        paragraph += " Nội dung được cập nhật." if language == "vi" else "内容已更新。"
    return [heading, paragraph, "Chỉ số | Đơn vị\n≥ 5 | µg/mL"]


class FixtureEnvironment:
    def __init__(self):
        self.revision, self.banner, self.drift = 1, "A", False
        self.requests = []
        environment = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                environment.requests.append(self.path)
                if self.path == "/robots.txt":
                    return self.send(200, b"User-agent: *\nAllow: /\nDisallow: /denied", "text/plain")
                if self.path == "/denied":
                    return self.send(200, b"should never fetch", "text/plain")
                if self.path == "/blocked":
                    return self.send(403, b"Access denied")
                if self.path == "/missing":
                    return self.send(404, b"Not found")
                if self.path == "/redirect-private":
                    self.send_response(302)
                    self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                    self.end_headers()
                    return
                if self.path == "/retry":
                    self.send_response(429)
                    self.send_header("Retry-After", "120")
                    self.end_headers()
                    return
                if self.path.startswith("/feed/"):
                    language = self.path.rsplit("/", 1)[-1]
                    data = f'<rss><channel><item><link>{environment.base}/{language}/article</link><description>excerpt only</description></item></channel></rss>'
                    return self.send(200, data.encode(), "application/xml")
                if self.path == "/sitemap.xml":
                    return self.send(200, f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>{environment.base}/sitemap-child.xml</loc></sitemap></sitemapindex>'.encode(), "application/xml")
                if self.path == "/sitemap-child.xml":
                    return self.send(200, f'<urlset><url><loc>{environment.base}/vi/article</loc></url></urlset>'.encode(), "application/xml")
                if self.path == "/api/list":
                    return self.send(200, canonical({"items": [{"url": environment.base + "/vi/article"}], "next": None}), "application/json")
                if self.path == "/api/body":
                    return self.send(200, canonical({"html": article("vi", environment.revision)}), "application/json")
                if self.path == "/shell":
                    return self.send(200, b'<html><head><meta charset="utf-8"></head><body><div id="app"></div><script>fetch("/api/body").then(r=>r.json()).then(d=>document.body.innerHTML=d.html)</script></body></html>')
                if self.path in {"/vi/", "/zh/", "/vi/page2"}:
                    lang = self.path.split("/")[1]
                    body = f'<html><main><a href="/{lang}/article?utm_source=x">Article</a><a href="/{lang}/article">Duplicate</a></main><a rel="next" href="/{lang}/page2">Next</a></html>'
                    return self.send(200, body.encode())
                if self.path in {"/vi/article", "/zh/article"}:
                    lang = self.path.split("/")[1]
                    etag = '"' + str(environment.revision) + environment.banner + str(environment.drift) + '"'
                    if self.headers.get("If-None-Match") == etag:
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.end_headers()
                        return
                    return self.send(200, article(lang, environment.revision, environment.banner, environment.drift).encode("utf-8"), etag=etag)
                return self.send(404, b"Not found")

            def send(self, status, body, mime="text/html; charset=utf-8", etag=None):
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                if etag:
                    self.send_header("ETag", etag)
                self.end_headers()
                self.wfile.write(body)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def source(self, language="vi"):
        return Source(source_id="fixture_" + language, name="Independent local fixture " + language, base_url=self.base + "/" + language + "/", language=language, policy=SourcePolicy(allowed_hosts=["127.0.0.1"], allowed_paths=["/"], discovery_urls=[self.base + "/feed/" + language, self.base + "/sitemap.xml", self.base + "/api/list"], approved=True, enabled=True, allow_store=True, allow_provider=True, license_policy="Synthetic fixture authored for this repository", min_delay_seconds=0, max_attempts=2, limits={"max_requests": 100, "max_cost_usd": 100}))

    def adapter(self, language="vi"):
        return SourceAdapter(source_id="fixture_" + language, template_id="article", version="fixture-v1", seed_urls=[self.base + "/" + language + "/"], discovery_methods=["rss"], feed_urls=[self.base + "/feed/" + language], article_url_patterns=[r"/" + language + r"/article(?:\?|$)"], quality_profile_approved=True, min_body_chars=30, max_link_density=0.5, fallback_extractor=False)

    @staticmethod
    def fetcher_factory(state, artifacts, source, run_id, **kwargs):
        return Fetcher(state, artifacts, source, run_id, guard=PolicyGuard(source, test_hosts={"127.0.0.1"}), **kwargs)

    def setup(self, pipeline, language="vi"):
        source, adapter = self.source(language), self.adapter(language)
        pipeline.register(source)
        uri = pipeline.artifacts.put(article(language).encode("utf-8"))
        blocks = expected(language)
        fixture = {"source_id": source.source_id, "template_id": adapter.template_id, "independent": True, "annotator": "repository-authored synthetic oracle; not a real-source gold label", "fixtures": [{"fixture_id": language + "_table", "artifact_uri": uri, "mime": "text/html", "headers": {"content-type": "text/html; charset=utf-8"}, "language": language, "expected_gate": "PASS", "expected_title": "Bệnh và triệu chứng" if language == "vi" else "健康知识", "expected_text": "\n\n".join(blocks), "expected_tables": 1, "expected_block_types": ["heading2", "paragraph", "table"], "critical_quotes": ["≥ 5", "µg/mL"]}]}
        gold_path = Path(pipeline.experiment.gold_dir) / (source.source_id + "__article.json")
        atomic_json(gold_path, fixture)
        candidate = pipeline.propose(source.source_id, adapter)
        report = pipeline.test_adapter(candidate, source.source_id + "__article")
        if not report["passed"]:
            raise AssertionError(report)
        pipeline.activate(candidate, report["report_id"], None)
        return source, adapter

