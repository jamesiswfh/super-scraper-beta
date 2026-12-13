"""Domain-scoped Brave discovery with bounded same-source link expansion.

Brave supplies seed URLs. The existing SSSBOT transport and HTMLScraper
retrieve pages and extract links; this module does not bypass their policies.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urldefrag, parse_qsl, urlencode, urlunsplit

from .domain_manager import AcquisitionDeferred
from .link_ledger import canonicalise_url


class SourceDiscoveryError(RuntimeError):
    pass


def normalise_domain(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("source_domain is required")
    value = value.strip().lower().rstrip(".")
    if "://" in value or "/" in value or "@" in value or ":" in value:
        raise ValueError("Provide a hostname only, without scheme, path, port or credentials")
    try:
        value = value.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("Invalid source domain") from exc
    if len(value) > 253 or not re.fullmatch(
        r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))+", value
    ):
        raise ValueError("Invalid source domain")
    return value


def _in_domain(url: str, domain: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host == domain or host.endswith("." + domain)


def _looks_like_feed_url(url: str) -> bool:
    """Cheap candidate hint only; the response parser verifies actual feed content."""
    parts = urlsplit(url)
    path = parts.path.lower()
    query = parts.query.lower()
    return (
        path.endswith((".xml", ".rss", ".atom"))
        or any(token in path for token in ("/feed", "/rss", "/atom"))
        or "outputtype=xml" in query
    )


def _is_navigation_candidate(url: str) -> bool:
    """Reject obvious publisher navigation/listing pages before spending fetch budget."""
    parts = urlsplit(url)
    segments = [segment.lower() for segment in parts.path.split("/") if segment]
    if not segments:
        return False
    blocked_roots = {
        "about", "team", "contact", "careers", "jobs", "search", "login",
        "signup", "register", "pricing", "products", "events", "press",
        "category", "categories", "tag", "tags", "topic", "topics", "author",
    }
    if segments[0] in blocked_roots:
        return False
    if len(segments) == 1 and segments[0] in {
        "news", "blog", "markets", "business", "research", "latest",
        "latest-news", "all-articles", "articles",
    }:
        return False
    return True


def _normalise_url(url: str) -> str | None:
    if not isinstance(url, str):
        return None
    url = urldefrag(url.strip())[0]
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or not parts.hostname:
            return None
        if parts.username or parts.password or parts.port not in (None, 443):
            return None
        return canonicalise_url(url)
    except ValueError:
        return None



def _safe_search_result_url(value: Any) -> str | None:
    """Retain safe URL metadata without credentials, fragments or sensitive query values."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return None
        if parts.username or parts.password or parts.port not in (None, 80, 443):
            return None
        if parts.scheme.lower() == "https":
            return canonicalise_url(value)
        host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        if not re.fullmatch(r"[a-z0-9.-]+", host):
            return None
        return urlunsplit(("http", host, parts.path or "/", "", ""))
    except (UnicodeError, ValueError):
        return None


@dataclass(frozen=True)
class SourceSearchQuery:
    source_domain: str
    keywords: str | None = None
    count: int = 20
    country: str = "ALL"

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_domain", normalise_domain(self.source_domain))
        keywords = self.keywords.strip() if isinstance(self.keywords, str) else None
        object.__setattr__(self, "keywords", keywords or None)
        if not 1 <= int(self.count) <= 20:
            raise ValueError("count must be between 1 and 20")
        if not re.fullmatch(r"[A-Z]{2,3}", self.country):
            raise ValueError("country must be a Brave country code such as GB or ALL")

    @property
    def brave_query(self) -> str:
        suffix = f" {self.keywords}" if self.keywords else ""
        intent = "(bitcoin OR cryptocurrency OR blockchain OR web3) (news OR research OR analysis OR markets)"
        exclusions = "-about -team -contact -careers -login -search -jobs -events"
        return f"site:{self.source_domain} {intent}{suffix} {exclusions}"


@dataclass(frozen=True)
class DiscoveredLink:
    url: str
    title: str | None
    description: str | None
    discovered_by: str
    parent_url: str | None
    source_domain: str
    depth: int


@dataclass
class SourceDiscoveryReport:
    source_domain: str
    query: str
    links: list[DiscoveredLink] = field(default_factory=list)
    scraped_pages: list[str] = field(default_factory=list)
    feed_urls: list[str] = field(default_factory=list)
    feed_entries: list[dict[str, Any]] = field(default_factory=list)
    external_links: list[DiscoveredLink] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    search_results: list[dict[str, Any]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)
    brave_response: dict[str, Any] | None = None
    search_count_requested: int = 20
    brave_search_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_domain": self.source_domain,
            "query": self.query,
            "links": [asdict(x) for x in self.links],
            "scraped_pages": list(self.scraped_pages),
            "feed_urls": list(self.feed_urls),
            "feed_entries": list(self.feed_entries),
            "feed_entry_count": len(self.feed_entries),
            "external_links": [asdict(x) for x in self.external_links],
            "errors": list(self.errors),
            "search_results": list(self.search_results),
            "documents": list(self.documents),
            "brave_response": self.brave_response,
            "search_count_requested": self.search_count_requested,
            "search_results_returned": len(self.search_results),
            "brave_search_calls": self.brave_search_calls,
        }


class BraveSourceSearch:
    """Small Brave Web Search adapter; requires an explicit caller-supplied API key."""

    ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, api_key: str | None = None, *, session: Any = None,
                 timeout: tuple[float, float] = (5.0, 20.0)):
        # Credentials must be supplied by the caller; never read ambient env vars.
        self.api_key = api_key
        if not isinstance(self.api_key, str) or not self.api_key.strip():
            raise ValueError("An explicit Brave API key is required")
        self.api_key = self.api_key.strip()
        if session is None:
            import requests
            session = requests.Session()
            session.trust_env = False
            session.verify = True
        self.session = session
        self.timeout = timeout
        self.last_response: dict[str, Any] | None = None

    def search(self, query: SourceSearchQuery) -> list[dict[str, Any]]:
        requested_at = datetime.now(timezone.utc).isoformat()
        request_params = {"q": query.brave_query, "count": query.count,
                          "country": query.country, "search_lang": "en"}
        request_record = {
            "schema_version": 1, "provider": "brave_web_search",
            "endpoint": self.ENDPOINT, "requested_at": requested_at,
            "query": request_params["q"], "parameters": request_params,
        }
        self.last_response = {**request_record, "request_state": "started"}
        try:
            response = self.session.get(
                self.ENDPOINT,
                params=request_params,
                headers={"Accept": "application/json",
                         "X-Subscription-Token": self.api_key},
                timeout=self.timeout,
                allow_redirects=False,
            )
        except Exception as exc:
            self.last_response = {
                **request_record,
                "request_state": "transport_error",
                "transport_error": f"{type(exc).__name__}: {exc}",
            }
            raise
        response_headers = {
            str(key): str(value) for key, value in getattr(response, "headers", {}).items()
            if str(key).lower() not in {"set-cookie", "authorization", "x-subscription-token"}
        }
        status_code = int(response.status_code)
        if status_code < 200 or status_code >= 300:
            self.last_response = {
                "schema_version": 1, "provider": "brave_web_search",
                "endpoint": self.ENDPOINT, "requested_at": requested_at,
                "query": request_params["q"], "parameters": request_params,
                "http_status": status_code, "response_headers": response_headers,
                "response_body": str(getattr(response, "text", "")),
            }
            raise SourceDiscoveryError(f"Brave API returned HTTP {status_code}")
        try:
            payload = response.json()
        except (ValueError, AttributeError) as exc:
            self.last_response = {
                "schema_version": 1, "provider": "brave_web_search",
                "endpoint": self.ENDPOINT, "requested_at": requested_at,
                "query": request_params["q"], "parameters": request_params,
                "http_status": status_code, "response_headers": response_headers,
                "response_body": str(getattr(response, "text", ""))[:100000],
                "parse_error": f"{type(exc).__name__}: {exc}",
            }
            raise SourceDiscoveryError("Brave API returned invalid JSON") from exc
        self.last_response = {
            "schema_version": 1, "provider": "brave_web_search",
            "endpoint": self.ENDPOINT, "requested_at": requested_at,
            "query": request_params["q"], "parameters": request_params,
            "http_status": status_code, "response_headers": response_headers,
            "payload": payload,
        }
        web = payload.get("web", {}) if isinstance(payload, dict) else {}
        results = web.get("results", []) if isinstance(web, dict) else []
        return results if isinstance(results, list) else []


class SourceDiscovery:
    """Search a domain, then expand only same-domain links from scraped pages.

    transport must be an approved SSSBOT HTTP transport (for example
    RequestsTransport or HTTPXTransport), and scraper an HTMLScraper instance.
    """

    def __init__(self, search: Any, transport: Any, scraper: Any,
                 url_allowed: Any = None):
        self.search = search
        self.transport = transport
        self.scraper = scraper
        self.url_allowed = url_allowed

    def discover(self, source_domain: str, *, keywords: str | None = None,
                 search_count: int = 20, scrape_limit: int = 10,
                 max_depth: int = 1, include_external_references: bool = True,
                 seed_urls: list[str] | None = None,
                 queued_links: list[dict[str, Any]] | None = None,
                 blacklisted_urls: set[str] | None = None,
                 use_brave: bool = True) -> SourceDiscoveryReport:
        domain = normalise_domain(source_domain)
        # Enforce the selected publisher allowlist before each redirect hop.
        controller = getattr(self.transport, "c", None)
        if controller is not None:
            controller.allowed_redirect_hosts = (domain,)
        if scrape_limit < 0 or max_depth < 0:
            raise ValueError("scrape_limit and max_depth must be non-negative")
        query = SourceSearchQuery(domain, keywords, search_count)
        report = SourceDiscoveryReport(domain, query.brave_query, search_count_requested=query.count)
        seen: set[str] = set()
        queue: deque[tuple[str, str, int, str | None, str | None]] = deque()

        seeds: list[dict[str, Any]] = []
        if use_brave:
            if self.search is None:
                report.errors.append({"url": "brave-search", "error": "Brave search is not configured"})
            else:
                try:
                    # One adapter call = one Brave results page. No offset/pagination is used.
                    report.brave_search_calls = 1
                    seeds = self.search.search(query)
                    raw_response = getattr(self.search, "last_response", None)
                    report.brave_response = raw_response if isinstance(raw_response, dict) else None
                except Exception as exc:
                    raw_response = getattr(self.search, "last_response", None)
                    report.brave_response = raw_response if isinstance(raw_response, dict) else None
                    # In "both" mode, still process a supplied manual URL if Brave is unavailable.
                    report.errors.append({"url": self.search.ENDPOINT if hasattr(self.search, "ENDPOINT") else "brave-search",
                                          "error": f"{type(exc).__name__}: {exc}"})

        for raw_url in seed_urls or []:
            url = _normalise_url(raw_url)
            if not url or not _in_domain(url, domain):
                report.errors.append({"url": str(raw_url), "error": "manual_seed_must_be_https_and_on_the_selected_publisher"})
                continue
            if url in seen:
                continue
            seen.add(url)
            link = DiscoveredLink(url, None, None, "manual_url", None, domain, 0)
            report.links.append(link)
            if scrape_limit:
                queue.append((url, "manual_url", 0, link.title, link.description))

        # Previously discovered URLs are acquired before spending another Brave call.
        # Insert in reverse so their original oldest-first order is retained.
        for item in reversed(queued_links or []):
            if not isinstance(item, dict):
                continue
            url = _normalise_url(item.get("url"))
            if not url or not _in_domain(url, domain) or url in seen:
                continue
            seen.add(url)
            title = item.get("title") if isinstance(item.get("title"), str) else None
            description = item.get("description") if isinstance(item.get("description"), str) else None
            link = DiscoveredLink(url, title, description, "ledger_queue", None, domain, 0)
            report.links.append(link)
            if scrape_limit:
                queue.appendleft((url, "ledger_queue", 0, title, description))

        for position, item in enumerate(seeds, 1):
            if not isinstance(item, dict):
                report.search_results.append({
                    "result_position": position, "url": None, "title": None,
                    "description": None, "decision": "rejected",
                    "reason": "invalid_result_record",
                })
                continue
            safe_url = _safe_search_result_url(item.get("url"))
            url = _normalise_url(item.get("url"))
            title = item.get("title") if isinstance(item.get("title"), str) else None
            description = item.get("description") if isinstance(item.get("description"), str) else None
            reason = None
            if not url:
                reason = "invalid_or_non_https_url"
            elif not _in_domain(url, domain):
                reason = "off_domain"
            elif url in seen:
                reason = "duplicate"
            elif url in (blacklisted_urls or set()):
                reason = "blacklisted_url"
            elif not _is_navigation_candidate(url):
                reason = "navigation_candidate"
            decision = "rejected" if reason else "accepted"
            report.search_results.append({
                "result_position": position, "url": safe_url,
                "title": title, "description": description,
                "decision": decision, "reason": reason,
            })
            if reason:
                continue
            seen.add(url)
            link = DiscoveredLink(url, title, description,
                                  "brave_search", None, domain, 0)
            report.links.append(link)
            if scrape_limit:
                queue.append((url, "brave_search", 0, link.title, link.description))

        scraped = 0
        article_attempted = 0
        feed_attempted = 0
        # A feed is a discovery document, not an article. Parse at most one feed
        # per publisher run, then spend scrape_limit on its article entries.
        while scrape_limit > 0 and queue and (article_attempted < scrape_limit or feed_attempted < 1):
            if article_attempted >= scrape_limit:
                # Once the article budget is spent, inspect only likely feed URLs.
                # The response content type and parser still decide whether it is a feed.
                while queue and not _looks_like_feed_url(queue[0][0]):
                    queue.popleft()
                if not queue:
                    break
            url, method, depth, title, description = queue.popleft()
            try:
                if self.url_allowed is not None and not self.url_allowed(url):
                    report.errors.append({"url": url, "error": "robots_policy_denied"})
                    article_attempted += 1
                    continue
                result = self.transport.get(url)
                if not _in_domain(result.url, domain):
                    report.errors.append({"url": url, "error": "redirect_outside_selected_publisher"})
                    article_attempted += 1
                    continue
                document = self.scraper.scrape(result, source_id=domain)
                if getattr(document, "is_feed", False):
                    serialise = getattr(document, "to_dict", None)
                    if callable(serialise):
                        report.documents.append(serialise())
                    feed_attempted += 1
                    if result.url not in report.feed_urls:
                        report.feed_urls.append(result.url)
                    for entry in getattr(document, "entries", []) or []:
                        entry_url = _normalise_url(entry.get("url"))
                        if entry_url and _in_domain(entry_url, domain):
                            report.feed_entries.append({
                                "url": entry_url,
                                "title": entry.get("title"),
                                "published": entry.get("published"),
                                "author": entry.get("author"),
                                "summary": entry.get("summary"),
                            })
                else:
                    if article_attempted >= scrape_limit:
                        continue
                    serialise = getattr(document, "to_dict", None)
                    if callable(serialise):
                        report.documents.append(serialise())
                    article_attempted += 1
                    scraped += 1
                    report.scraped_pages.append(result.url)
            except Exception as exc:
                article_attempted += 1
                error = {"url": url, "error": f"{type(exc).__name__}: {exc}"}
                if isinstance(exc, AcquisitionDeferred) and exc.domain:
                    error["deferral"] = {
                        "domain": exc.domain,
                        "cooldown_seconds": exc.cooldown_seconds,
                        "cooldown_source": exc.cooldown_source,
                        "publisher_retry_after_seconds": exc.publisher_retry_after_seconds,
                        "retry_after_header_present": exc.retry_after_header_present,
                    }
                raw_ref = getattr(self.scraper, "last_raw_ref", None)
                raw_hash = getattr(self.scraper, "last_raw_sha256", None)
                if isinstance(raw_ref, str):
                    error["raw_response_ref"] = raw_ref
                    if isinstance(raw_hash, str):
                        error["raw_response_sha256"] = raw_hash
                report.errors.append(error)
                continue

            # Feed entries are direct article candidates, not recursive HTML
            # expansion. They remain eligible at max_depth=0.
            if depth >= max_depth and not getattr(document, "is_feed", False):
                continue
            discovered_links = []
            for raw in document.links:
                target = _normalise_url(raw.get("url"))
                if not target:
                    continue
                if not _in_domain(target, domain):
                    if include_external_references and target not in {x.url for x in report.external_links}:
                        report.external_links.append(DiscoveredLink(
                            target, raw.get("title") or raw.get("text"),
                            raw.get("description"), "page_scrape",
                            result.url, domain, depth + 1))
                    continue
                if target in seen or target in (blacklisted_urls or set()):
                    continue
                seen.add(target)
                discovered = DiscoveredLink(
                    target, raw.get("title") or raw.get("text"),
                    raw.get("description"), "page_scrape",
                    result.url, domain, depth + 1)
                report.links.append(discovered)
                discovered_links.append((target, "page_scrape", depth + 1,
                                          discovered.title, discovered.description))
            # Put feed entries ahead of unrelated search seeds so a one-article
            # trial actually fetches an item from the selected feed.
            if getattr(document, "is_feed", False):
                for item in reversed(discovered_links):
                    queue.appendleft(item)
            else:
                queue.extend(discovered_links)
        return report
