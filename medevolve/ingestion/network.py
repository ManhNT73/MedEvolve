"""One policy/budget boundary for discovery, fetch and browser requests."""
from __future__ import annotations

import email.utils
import ipaddress
import json
import random
import re
import socket
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from .models import Source, SourceAdapter, canonical, digest, utcnow, uid

USER_AGENT = "MedEvolveResearch/0.1"


class AcquisitionError(Exception):
    def __init__(self, code: str, retryable=False, details=None):
        super().__init__(code)
        self.code, self.retryable, self.details = code, retryable, details or {}


def normalize_url(url: str, drop_keys=()) -> str:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise AcquisitionError("OUT_OF_SCOPE")
    host = parts.hostname.lower().encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError as exc:
        raise AcquisitionError("OUT_OF_SCOPE") from exc
    netloc = host if port in (None, 80 if parts.scheme == "http" else 443) else f"{host}:{port}"
    # Never lowercase paths, remove ID/language query keys, or decode reserved separators.
    path = parts.path or "/"
    if "\\" in path or re.search(r"%2f|%5c|%2e", path, re.I) or any(p in {".", ".."} for p in path.split("/")):
        raise AcquisitionError("OUT_OF_SCOPE")
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in drop_keys])
    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


class PolicyGuard:
    def __init__(self, source: Source, *, resolver=None, test_hosts=()):
        self.source = source
        self.resolver = resolver or socket.getaddrinfo
        # Test-only injection in Python, never read from user/model config.
        self.test_hosts = set(test_hosts)
        self.survey_urls = set()

    def in_scope(self, url, *, discovery=False):
        """Host/path scope of the current policy only (no DNS, no onboarding check): `check` without the
        network part. Used to skip frontier URLs discovered under an earlier, wider policy."""
        try:
            url = normalize_url(url)
        except AcquisitionError:
            return False
        p = urlsplit(url)
        policy = self.source.policy
        if p.hostname not in policy.allowed_hosts:
            return False
        endpoints = {normalize_url(u) for u in policy.discovery_urls}
        allowed_path = any(p.path == prefix.rstrip("/") or p.path.startswith(prefix if prefix.endswith("/") else prefix + "/") for prefix in policy.allowed_paths)
        return allowed_path or (discovery and (url in endpoints or url == normalize_url(self.source.base_url)))

    def check(self, url, *, discovery=False, resource=False, survey=False):
        url = normalize_url(url)
        p = urlsplit(url)
        policy = self.source.policy
        if p.hostname not in policy.allowed_hosts:
            raise AcquisitionError("OUT_OF_SCOPE")
        if p.port not in (None, 80, 443) and p.hostname not in self.test_hosts:
            raise AcquisitionError("OUT_OF_SCOPE")
        seed = normalize_url(self.source.base_url)
        endpoints = {normalize_url(u) for u in policy.discovery_urls}
        robots = p.path == "/robots.txt" and not p.query
        allowed_path = any(p.path == prefix.rstrip("/") or p.path.startswith(prefix if prefix.endswith("/") else prefix + "/") for prefix in policy.allowed_paths)
        if resource:
            allowed_path = allowed_path or any(p.path.startswith(prefix) for prefix in policy.resource_paths.get(p.hostname, []))
        allowed = robots or (discovery and (url in endpoints or url == seed)) or allowed_path
        if survey:
            same_seed = (p.hostname, p.path, p.query) == (urlsplit(seed).hostname, urlsplit(seed).path, urlsplit(seed).query) and p.scheme == "https"
            allowed = robots or url == seed or same_seed or url in endpoints or url in self.survey_urls
        if not allowed:
            raise AcquisitionError("OUT_OF_SCOPE")
        if not survey and not (policy.approved and policy.enabled and policy.allow_store and policy.license_policy):
            raise AcquisitionError("SOURCE_ONBOARDING_REQUIRED")
        if p.hostname in self.test_hosts:
            return url, "127.0.0.1"
        try:
            addresses = sorted({entry[4][0] for entry in self.resolver(p.hostname, p.port or (443 if p.scheme == "https" else 80), type=socket.SOCK_STREAM)})
        except OSError as exc:
            raise AcquisitionError("DNS_FAILED", True) from exc
        if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
            raise AcquisitionError("PRIVATE_ADDRESS_DENIED")
        return url, addresses[0]


class Budget:
    def __init__(self, state, run_id):
        self.state, self.run_id = state, run_id

    def snapshot(self):
        run = self.state.one("SELECT * FROM ingestion_runs WHERE run_id=?", (self.run_id,))
        return json.loads(run["budget"])

    def reserve(self, **increments):
        with self.state.transaction():
            run = self.state.one("SELECT * FROM ingestion_runs WHERE run_id=?", (self.run_id,))
            limits = json.loads(run["config"])["effective_limits"]
            used = json.loads(run["budget"])
            if datetime.now(timezone.utc) >= datetime.fromisoformat(run["deadline"]):
                raise AcquisitionError("BUDGET_EXHAUSTED", details={"limit": "deadline", "deadline": run["deadline"]})
            for key, value in used.items():
                ceiling = limits.get("max_" + key, float("inf"))
                if value > ceiling + 1e-10:
                    raise AcquisitionError("BUDGET_EXHAUSTED", details={"limit": key, "used": value, "ceiling": ceiling})
            for key, value in increments.items():
                ceiling = limits.get("max_" + key)
                if ceiling is not None and used.get(key, 0) + value > ceiling + 1e-10:
                    raise AcquisitionError("BUDGET_EXHAUSTED", details={"limit": key, "used": used.get(key, 0), "requested": value, "ceiling": ceiling})
                used[key] = used.get(key, 0) + value
            self.state.db.execute("UPDATE ingestion_runs SET budget=? WHERE run_id=?", (canonical(used).decode(), self.run_id))
        return used

    def reconcile(self, reserved_tokens, reserved_cost, tokens, cost):
        # An uncertain remote call retains its full reservation; never silently reset it.
        with self.state.transaction():
            used = self.snapshot()
            used["tokens"] = used.get("tokens", 0) - reserved_tokens + tokens
            used["cost_usd"] = used.get("cost_usd", 0) - reserved_cost + cost
            self.state.db.execute("UPDATE ingestion_runs SET budget=? WHERE run_id=?", (canonical(used).decode(), self.run_id))


class Fetcher:
    def __init__(self, state, artifacts, source, run_id, *, client=None, guard=None, sleep=time.sleep, survey=False):
        self.state, self.artifacts, self.source, self.run_id = state, artifacts, source, run_id
        self.budget = Budget(state, run_id)
        self.guard = guard or PolicyGuard(source)
        self.pin_dns = client is None
        self.client = client or httpx.Client(trust_env=False, timeout=source.policy.timeout_seconds, follow_redirects=False)
        self.sleep, self.survey = sleep, survey
        self.robots = {}
        self.last_request = {}
        self.host_delays = {}

    def close(self):
        self.client.close()

    def _request(self, url, headers, *, discovery=False, resource=False, robots=False):
        url, ip = self.guard.check(url, discovery=discovery, resource=resource, survey=self.survey)
        parts = urlsplit(url)
        if not robots and self.source.policy.respect_robots:
            self.check_robots(url)
        delay = max(self.source.policy.min_delay_seconds, self.host_delays.get(parts.netloc, 0))
        self.sleep(max(0, delay - (time.monotonic() - self.last_request.get(parts.netloc, 0))))
        self.budget.reserve(requests=1)
        target, extensions = url, {}
        if self.pin_dns and parts.hostname not in self.guard.test_hosts:
            target = str(httpx.URL(url).copy_with(host=ip))
            headers = {**headers, "Host": parts.netloc}
            extensions = {"sni_hostname": parts.hostname}
        self.last_request[parts.netloc] = time.monotonic()
        with self.client.stream("GET", target, headers=headers, extensions=extensions) as response:
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > self.source.policy.max_response_bytes:
                    raise AcquisitionError("RESPONSE_TOO_LARGE")
            return response.status_code, dict(response.headers), bytes(body)

    def check_robots(self, url):
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.robots:
            # Redirects on robots are checked through the same scope/address boundary.
            current = origin + "/robots.txt"
            for _ in range(self.source.policy.max_redirects + 1):
                status, headers, raw = self._request(current, {"User-Agent": USER_AGENT}, discovery=True, robots=True)
                self._record(current, current, [], status, headers, raw, "ROBOTS", 1, digest([current, "robots"]))
                if status in {301, 302, 303, 307, 308}:
                    current = urljoin(current, headers.get("location", ""))
                    continue
                break
            else:
                raise AcquisitionError("ROBOTS_UNAVAILABLE", True)
            if status in {404, 410}:
                raw = b"User-agent: *\nAllow: /"
            elif status >= 400 or status < 200:
                raise AcquisitionError("ROBOTS_UNAVAILABLE", True)
            parser = RobotFileParser()
            parser.parse(raw.decode("utf-8", errors="replace").splitlines())
            self.robots[origin] = parser
            crawl_delay = parser.crawl_delay(USER_AGENT) or parser.crawl_delay("*")
            if crawl_delay:
                self.host_delays[p.netloc] = crawl_delay
        if not self.robots[origin].can_fetch(USER_AGENT, url):
            raise AcquisitionError("ROBOTS_DENIED")

    def _record(self, requested, final, redirects, status, headers, raw, result, attempt, key):
        uri = self.artifacts.put(raw) if raw is not None else None
        fetch_id = uid("fetch")
        mime = headers.get("content-type", "").split(";")[0].lower()
        # Credentials and cookies are not persisted in snapshots or controller observations.
        safe_headers = {k: v for k, v in headers.items() if k.lower() not in {"set-cookie", "authorization", "proxy-authorization"}}
        self.state.db.execute("INSERT INTO source_fetches VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (fetch_id, self.source.source_id, self.run_id, requested, final, key, utcnow(), status, canonical(safe_headers).decode(), canonical(redirects).decode(), uri, digest(raw) if raw is not None else None, mime, result, attempt))
        return self.state.one("SELECT * FROM source_fetches WHERE fetch_id=?", (fetch_id,))

    def fetch(self, url, *, discovery=False, conditional=True):
        url = normalize_url(url)
        self.guard.check(url, discovery=discovery, survey=self.survey)
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml,application/json,application/pdf,*/*;q=0.5", "Accept-Language": self.source.language}
        key = digest([url, headers["Accept"], headers["Accept-Language"]])
        baseline = self.state.one("SELECT * FROM source_fetches WHERE source_id=? AND representation_key=? AND status=200 AND result_code='OK' ORDER BY fetched_at DESC LIMIT 1", (self.source.source_id, key))
        if baseline and conditional:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(baseline["fetched_at"])).total_seconds()
            if age < self.source.policy.unconditional_interval_seconds:
                old_headers = json.loads(baseline["headers"])
                if old_headers.get("etag"):
                    headers["If-None-Match"] = old_headers["etag"]
                elif old_headers.get("last-modified"):
                    headers["If-Modified-Since"] = old_headers["last-modified"]
        last_error = None
        for attempt in range(1, self.source.policy.max_attempts + 1):
            current, redirects = url, []
            try:
                for hop in range(self.source.policy.max_redirects + 1):
                    status, response_headers, raw = self._request(current, headers, discovery=discovery)
                    if status in {301, 302, 303, 307, 308}:
                        self._record(url, current, redirects, status, response_headers, raw, "REDIRECT", attempt, key)
                        if hop == self.source.policy.max_redirects or not response_headers.get("location"):
                            raise AcquisitionError("REDIRECT_LIMIT")
                        current = normalize_url(urljoin(current, response_headers["location"]))
                        self.guard.check(current, discovery=discovery, survey=self.survey)
                        redirects.append(current)
                        continue
                    break
                if status == 304:
                    cached_observation = self._record(url, current, redirects, status, response_headers, None, "NOT_MODIFIED", attempt, key)
                    if baseline:
                        try:
                            self.artifacts.read(baseline["raw_uri"])
                        except (OSError, ValueError):
                            baseline = None
                    if not baseline:
                        headers.pop("If-None-Match", None)
                        headers.pop("If-Modified-Since", None)
                        # One unconditional retry is allowed even at the final configured attempt.
                        status, response_headers, raw = self._request(current, headers, discovery=discovery)
                        if status == 304:
                            raise AcquisitionError("CACHE_BASELINE_MISSING")
                    else:
                        row = cached_observation
                        row["raw_uri"], row["raw_hash"], row["mime"] = baseline["raw_uri"], baseline["raw_hash"], baseline["mime"]
                        self.state.db.execute("UPDATE source_fetches SET raw_uri=?,raw_hash=?,mime=? WHERE fetch_id=?", (row["raw_uri"], row["raw_hash"], row["mime"], row["fetch_id"]))
                        return row
                result = "OK" if status == 200 else "ACCESS_BLOCKED" if status in {401, 403} else "REMOVAL_SUSPECTED" if status in {404, 410} else "HTTP_ERROR"
                row = self._record(url, current, redirects, status, response_headers, raw, result, attempt, key)
                if status not in {429, 500, 502, 503, 504}:
                    return row
                retry_after = response_headers.get("retry-after")
                delay = 2 ** (attempt - 1) + random.uniform(0, 0.2)
                if retry_after:
                    try:
                        delay = max(delay, float(retry_after))
                    except ValueError:
                        try:
                            delay = max(delay, (email.utils.parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                        except (ValueError, TypeError):
                            pass
                # Persist long waits instead of sleeping beyond a research worker's deadline.
                if delay > 60:
                    raise AcquisitionError("RETRY_WAIT", True, {"retry_after_seconds": delay})
                if attempt < self.source.policy.max_attempts:
                    self.sleep(delay)
                last_error = AcquisitionError("RETRY_WAIT", True, {"retry_after_seconds": delay})
            except httpx.HTTPError as exc:
                self._record(url, current, redirects, 0, {}, None, "NETWORK_ERROR", attempt, key)
                last_error = AcquisitionError("NETWORK_ERROR", True)
                if attempt < self.source.policy.max_attempts:
                    self.sleep(min(2 ** attempt, 10))
        raise last_error or AcquisitionError("FETCH_FAILED")


def render(fetcher: Fetcher, fetch, adapter: SourceAdapter):
    if fetch["status"] not in {200, 304} or not adapter.render_wait_selector:
        raise AcquisitionError("RENDER_DEFERRED")
    from playwright.sync_api import sync_playwright, Error as BrowserError

    fetcher.budget.reserve(rendered_pages=1)
    mappings = []
    for host in fetcher.source.policy.allowed_hosts:
        if host in fetcher.guard.test_hosts:
            continue
        addresses = fetcher.guard.resolver(host, 443, type=socket.SOCK_STREAM)
        ips = sorted({a[4][0] for a in addresses})
        if any(not ipaddress.ip_address(ip).is_global for ip in ips):
            raise AcquisitionError("PRIVATE_ADDRESS_DENIED")
        mappings.append(f"MAP {host} {ips[0]}")
    denied, resources = [], []
    def route_request(route):
        try:
            fetcher.guard.check(route.request.url, resource=True)
            if route.request.resource_type in {"image", "media", "font"}:
                route.abort()
                return
            if route.request.method != "GET":
                raise AcquisitionError("BROWSER_METHOD_DENIED")
            # Fulfill through the same bounded, DNS-pinned HTTP downloader. The
            # browser never opens an unchecked socket, and decoded byte caps apply
            # to scripts and API subrequests as well as the initial HTML.
            headers = {"User-Agent": USER_AGENT, "Accept": route.request.headers.get("accept", "*/*")}
            status, response_headers, body = fetcher._request(route.request.url, headers, resource=True)
            resource = fetcher._record(route.request.url, route.request.url, [], status, response_headers, body, "BROWSER_RESOURCE", 1, digest([route.request.url, "browser"]))
            resources.append(resource["raw_uri"])
            if status in {401, 403}:
                raise AcquisitionError("ACCESS_BLOCKED")
            response_headers = {k: v for k, v in response_headers.items() if k not in {"content-encoding", "content-length", "transfer-encoding", "set-cookie"}}
            route.fulfill(status=status, headers=response_headers, body=body)
        except AcquisitionError as exc:
            denied.append({"url": route.request.url, "reason": exc.code})
            route.abort()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--host-resolver-rules=" + ", ".join(mappings), "--disable-quic"])
            try:
                context = browser.new_context(user_agent=USER_AGENT, service_workers="block", accept_downloads=False)
                context.route("**/*", route_request)
                context.route_web_socket("**/*", lambda socket: socket.close())
                page = context.new_page()
                page.goto(fetch["final_url"], wait_until="domcontentloaded", timeout=30000)
                page.wait_for_selector(adapter.render_wait_selector, timeout=30000)
                fetcher.guard.check(page.url)
                raw = page.content().encode("utf-8")
                if len(raw) > fetcher.source.policy.max_response_bytes:
                    raise AcquisitionError("RESPONSE_TOO_LARGE")
                if denied:
                    raise AcquisitionError("RENDER_RESOURCE_DENIED", details={"denied": denied})
                result = fetcher._record(fetch["requested_url"], page.url, [], 200, {"content-type": "text/html; charset=utf-8"}, raw, "RENDERED", 1, digest([fetch["fetch_id"], "rendered"]))
                result["component_artifacts"] = resources
                return result
            finally:
                browser.close()
    except BrowserError as exc:
        raise AcquisitionError("RENDER_FAILED", details={"error": str(exc)[:300]}) from exc
