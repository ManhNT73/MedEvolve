from __future__ import annotations

import gzip
import io
import json
import re
from urllib.parse import urljoin

from lxml import etree

from .models import canonical, utcnow, uid
from .network import AcquisitionError, normalize_url
from .parsing import html_tree, pointer, select


def classify(url, adapter):
    if re.search(r"\.pdf(?:\?|$)", url, re.I):
        return "ATTACHMENT"
    if any(re.search(pattern, url) for pattern in adapter.article_url_patterns):
        return "ARTICLE"
    if any(re.search(pattern, url) for pattern in adapter.listing_url_patterns):
        return "LISTING"
    return "UNKNOWN"


class Discovery:
    def __init__(self, state, artifacts, fetcher, source, adapter):
        self.state, self.artifacts, self.fetcher = state, artifacts, fetcher
        self.source, self.adapter = source, adapter

    def enqueue(self, url, parent, method, role=None, depth=0):
        try:
            url = normalize_url(urljoin(parent, url), self.adapter.drop_query_keys)
            if any(re.search(p, url) for p in self.adapter.excluded_path_patterns):
                raise AcquisitionError("CRAWL_TRAP")
            self.fetcher.guard.check(url, discovery=role in {"LISTING", "DISCOVERY_ENDPOINT"})
        except (AcquisitionError, ValueError) as exc:
            self.state.audit("system_ingester", getattr(exc, "code", "OUT_OF_SCOPE"), self.source.source_id, self.fetcher.run_id, {"url": url, "parent": parent})
            return False
        now = utcnow()
        existed = self.state.one("SELECT frontier_id FROM url_frontier WHERE source_id=? AND normalized_url=?", (self.source.source_id, url))
        self.state.db.execute("INSERT INTO url_frontier(frontier_id,source_id,normalized_url,url_role,discovered_from,discovery_method,depth,first_seen_at,last_seen_at,next_fetch_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id,normalized_url) DO UPDATE SET last_seen_at=excluded.last_seen_at", (uid("url"), self.source.source_id, url, role or classify(url, self.adapter), parent, method, depth, now, now, now))
        return not bool(existed)

    def discover(self, channel, endpoint, checkpoint=None):
        checkpoint = checkpoint or {}
        pending = checkpoint.get("pending", [[endpoint, 0]])
        visited = set(checkpoint.get("visited", []))
        self.page_count = checkpoint.get("page_count", 0) if checkpoint.get("window_run_id") == self.fetcher.run_id else 0
        added, fetched = 0, []
        while pending:
            url, depth = pending[0]
            if url in visited:
                pending.pop(0)
                continue
            if self.page_count >= self.adapter.max_pagination_pages:
                return {"pending": pending, "visited": sorted(visited), "new_urls": added, "fetch_ids": fetched, "complete": False, "result_code": "PAGINATION_LIMIT"}
            # Persist before any network call; a failed call leaves its URL pending.
            self.save_checkpoint(channel, endpoint, pending, visited)
            fetch = self.fetcher.fetch(url, discovery=True)
            fetched.append(fetch["fetch_id"])
            if fetch["status"] not in {200, 304}:
                raise AcquisitionError(fetch["result_code"])
            raw = self.artifacts.read(fetch["raw_uri"])
            next_urls = []
            if channel in {"rss", "sitemap"}:
                if raw.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:
                        raw = zipped.read(self.source.policy.max_response_bytes + 1)
                    if len(raw) > self.source.policy.max_response_bytes:
                        raise AcquisitionError("RESPONSE_TOO_LARGE")
                tree = etree.fromstring(raw, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
                if tree.getroottree().docinfo.doctype:
                    raise AcquisitionError("XML_DTD_DENIED")
                root = etree.QName(tree).localname
                if root == "sitemapindex":
                    if depth >= self.adapter.max_sitemap_depth:
                        raise AcquisitionError("SITEMAP_DEPTH_LIMIT")
                    next_urls = [(n.text, depth + 1) for n in tree.xpath('//*[local-name()="sitemap"]/*[local-name()="loc"]') if n.text]
                elif root == "urlset":
                    for node in tree.xpath('//*[local-name()="url"]/*[local-name()="loc"]'):
                        if node.text:
                            added += self.enqueue(node.text, url, "sitemap")
                else:
                    for item in tree.xpath('//*[local-name()="item" or local-name()="entry"]'):
                        for link in item.xpath('./*[local-name()="link"]'):
                            target = link.get("href") or link.text
                            if target and link.get("rel", "alternate") == "alternate":
                                added += self.enqueue(target, url, "rss", "ARTICLE")
                    next_urls = [(link.get("href"), depth) for link in tree.xpath('//*[local-name()="link" and @rel="next"]') if link.get("href")]
            elif channel == "api":
                data = json.loads(raw)
                items = pointer(data, self.adapter.api_items_pointer)
                if not isinstance(items, list):
                    raise AcquisitionError("DISCOVERY_SCHEMA_ERROR")
                for item in items:
                    if isinstance(item, dict) and item.get(self.adapter.api_url_field):
                        added += self.enqueue(item[self.adapter.api_url_field], url, "api", "ARTICLE")
                next_url = pointer(data, self.adapter.api_next_pointer)
                if isinstance(next_url, str) and next_url:
                    next_urls.append((urljoin(url, next_url), depth))
            else:
                tree, _ = html_tree(raw, json.loads(fetch["headers"]))
                for node in select(tree, self.adapter.listing_link_selector):
                    if node.get("href"):
                        target = urljoin(url, node.get("href"))
                        role = classify(target, self.adapter)
                        if role == "LISTING":
                            if depth < self.adapter.max_listing_depth:
                                next_urls.append((target, depth + 1))
                            else:
                                self.state.audit("system_ingester", "LISTING_DEPTH_LIMIT", self.source.source_id, self.fetcher.run_id, {"url": target})
                        else:
                            added += self.enqueue(target, url, "html_listing", role, depth + 1)
                if self.adapter.next_page_selector:
                    next_urls += [(urljoin(url, n.get("href")), depth) for n in select(tree, self.adapter.next_page_selector) if n.get("href")]
            pending.pop(0)
            visited.add(url)
            self.page_count += 1
            for next_url, next_depth in next_urls:
                next_url = normalize_url(urljoin(url, next_url), self.adapter.drop_query_keys)
                self.fetcher.guard.check(next_url, discovery=True)
                if next_url not in visited and [next_url, next_depth] not in pending:
                    pending.append([next_url, next_depth])
            self.save_checkpoint(channel, endpoint, pending, visited)
        return {"pending": [], "visited": sorted(visited), "new_urls": added, "fetch_ids": fetched, "complete": True}

    def save_checkpoint(self, channel, endpoint, pending, visited):
        row = self.state.one("SELECT checkpoint FROM ingestion_runs WHERE run_id=?", (self.fetcher.run_id,))
        value = json.loads(row["checkpoint"])
        value.setdefault("discovery", {})[channel + ":" + endpoint] = {"pending": pending, "visited": sorted(visited), "page_count": self.page_count, "window_run_id": self.fetcher.run_id}
        self.state.db.execute("UPDATE ingestion_runs SET checkpoint=? WHERE run_id=?", (canonical(value).decode(), self.fetcher.run_id))
