"""Policy-aware HTML and RSS/Atom extraction built on the SSSBOT HTTP Engine.

This module performs no network access itself. Callers must supply an HTTPResult
obtained through an approved SSSBOT transport.
"""
from __future__ import annotations

import hashlib
import feedparser
import gzip
import os
import tempfile
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urldefrag

from lxml import etree, html as lxml_html
from selectolax.lexbor import LexborHTMLParser
import extruct
import trafilatura


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


def _safe_json(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return str(value)


@dataclass
class ScrapedDocument:
    schema_version: str
    document_id: str
    source_id: str
    requested_url: str
    final_url: str
    canonical_url: str | None
    fetched_at: str
    title: str | None
    description: str | None
    author: str | None
    published_at: str | None
    modified_at: str | None
    language: str | None
    content: str
    headings: list[dict[str, str]] = field(default_factory=list)
    links: list[dict[str, str | None]] = field(default_factory=list)
    structured_data: dict[str, Any] = field(default_factory=dict)
    raw_html_ref: str | None = None
    raw_html_sha256: str | None = None
    content_sha256: str = ""
    extractor_version: str = "1.0.0"
    http_status: int = 200
    content_type: str | None = None
    response_headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_observation(self) -> dict[str, Any]:
        """Return a neutral observation envelope; no BOT-specific interpretation."""
        return {
            "schema_version": "1.0",
            "observation_type": "web_document",
            "observed_at": self.fetched_at,
            "source": {"source_id": self.source_id, "url": self.final_url},
            "title": self.title,
            "url": self.canonical_url or self.final_url,
            "summary": self.description,
            "content": self.content,
            "tags": [],
            "fingerprint": self.content_sha256,
            "record": self.to_dict(),
        }


@dataclass
class RSSFeedDocument:
    """Normalised RSS/Atom feed result with entry links for bounded discovery."""
    requested_url: str
    final_url: str
    title: str | None
    description: str | None
    published_at: str | None
    content: str
    links: list[dict[str, str | None]]
    content_sha256: str
    raw_html_sha256: str
    http_status: int
    content_type: str | None
    is_feed: bool = True
    entries: list[dict[str, Any]] = field(default_factory=list)
    raw_html_ref: str | None = None
    response_headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HTMLScraper:
    """Extract a normalised document from an HTTPResult without making requests."""

    def __init__(self, *, raw_store: str | Path | None = None,
                 max_html_bytes: int = 10 * 1024 * 1024,
                 max_html_chars: int | None = None,
                 include_links: bool = True):
        # max_html_chars is retained as a compatibility alias; the limit is bytes.
        if max_html_chars is not None:
            max_html_bytes = max_html_chars
        if max_html_bytes < 1:
            raise ValueError("max_html_bytes must be positive")
        self.raw_store = Path(raw_store) if raw_store else None
        self.max_html_bytes = max_html_bytes
        self.include_links = include_links
        self.last_raw_ref: str | None = None
        self.last_raw_sha256: str | None = None

    def scrape(self, result: Any, *, source_id: str | None = None) -> ScrapedDocument | RSSFeedDocument:
        self.last_raw_ref = None
        self.last_raw_sha256 = None
        content_type = self._header(result.headers, "content-type")
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        feed_types = {
            "application/rss+xml", "application/atom+xml",
            "application/xml", "text/xml", "application/rdf+xml",
        }
        body = bytes(result.body)
        if len(body) > self.max_html_bytes:
            raise ValueError("HTML body exceeds scraper limit")
        feed_candidate = None
        if media_type in {"", "text/html", "application/xhtml+xml"}:
            feed_candidate = feedparser.parse(body)
        is_feed = media_type in feed_types or bool(getattr(feed_candidate, "version", ""))
        raw_hash = hashlib.sha256(body).hexdigest()
        extension = "xml" if is_feed or media_type.endswith("+xml") else (
            "html" if media_type in {"", "text/html", "application/xhtml+xml"} else "bin"
        )
        raw_ref = self._preserve_raw(body, raw_hash, extension=extension)
        self.last_raw_ref = raw_ref
        self.last_raw_sha256 = raw_hash
        if is_feed:
            return self._scrape_feed(result, content_type, raw_ref=raw_ref, raw_hash=raw_hash)
        if content_type and media_type not in {"text/html", "application/xhtml+xml"}:
            raise ValueError(f"Unsupported content type: {content_type}")
        markup = result.text
        if not markup.strip():
            raise ValueError("Empty HTML document")

        parser = LexborHTMLParser(markup)
        tree = lxml_html.fromstring(markup)
        final_url = result.url
        requested_url = result.requested_url
        metadata = self._metadata(parser, tree, final_url)
        # Remove common page chrome before article extraction.
        clean_tree = lxml_html.fromstring(markup)
        chrome_xpath = (
            "//script|//style|//noscript|//nav|//footer|//header|//aside|"
            "//form|//*[@role='navigation']|//*[@role='banner']|"
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' navigation ')]|"
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' site-footer ')]"
        )
        for node in clean_tree.xpath(chrome_xpath):
            parent = node.getparent()
            if parent is not None:
                parent.remove(node)
        cleaned_markup = lxml_html.tostring(clean_tree, encoding="unicode")
        extracted = trafilatura.extract(
            cleaned_markup, url=final_url, include_links=False, include_images=False,
            include_tables=True, output_format="txt", favor_precision=True,
        )
        content = _clean(extracted) or self._fallback_text(clean_tree)
        headings = self._headings(parser)
        links = self._links(parser, final_url) if self.include_links else []
        structured = self._structured(markup, final_url)
        canonical = metadata.get("canonical")
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        identity = canonical or final_url
        document_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        sid = source_id or (urlsplit(final_url).hostname or "unknown").lower()

        return ScrapedDocument(
            schema_version="1.0", document_id=document_id, source_id=sid,
            requested_url=requested_url, final_url=final_url,
            canonical_url=canonical, fetched_at=_now(),
            title=metadata.get("title"), description=metadata.get("description"),
            author=metadata.get("author"), published_at=metadata.get("published_at"),
            modified_at=metadata.get("modified_at"), language=metadata.get("language"),
            content=content, headings=headings, links=links,
            structured_data=structured, raw_html_ref=raw_ref,
            raw_html_sha256=raw_hash, content_sha256=content_hash,
            http_status=int(result.status_code), content_type=content_type,
            response_headers=self._safe_response_headers(result.headers),
        )

    def _scrape_feed(
        self, result: Any, content_type: str | None, *,
        raw_ref: str | None = None, raw_hash: str | None = None,
    ) -> RSSFeedDocument:
        """Parse an RSS/Atom XML response without treating it as an HTML article."""
        body = bytes(result.body)
        if len(body) > self.max_html_bytes:
            raise ValueError("Feed body exceeds scraper limit")
        parsed = feedparser.parse(body)
        if not getattr(parsed, "version", ""):
            raise ValueError("Unsupported XML document: not a recognised RSS or Atom feed")

        feed = parsed.get("feed", {})
        feed_title = _clean(feed.get("title"))
        feed_description = _clean(feed.get("subtitle") or feed.get("description"))
        links: list[dict[str, str | None]] = []
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        base_host = urlsplit(result.url).hostname
        summaries: list[str] = []

        for entry in parsed.get("entries", []):
            target = entry.get("link")
            if not target:
                alternatives = [
                    item.get("href") for item in entry.get("links", [])
                    if item.get("href") and item.get("rel", "alternate") == "alternate"
                ]
                target = alternatives[0] if alternatives else None
            if not target:
                continue
            absolute = urljoin(result.url, str(target))
            parts = urlsplit(absolute)
            if parts.scheme not in {"http", "https"} or not parts.hostname or absolute in seen:
                continue
            seen.add(absolute)
            title = _clean(entry.get("title"))
            summary = _clean(entry.get("summary") or entry.get("description"))
            links.append({
                "url": absolute,
                "text": title,
                "title": title,
                "description": summary,
                "rel": "alternate",
                "scope": "internal" if (parts.hostname == base_host or parts.hostname.endswith("." + (base_host or "")) or (base_host or "").endswith("." + parts.hostname)) else "external",
            })
            entries.append({
                "url": absolute,
                "title": title,
                "published": entry.get("published") or entry.get("updated"),
                "author": _clean(entry.get("author")),
                "summary": summary,
            })
            if summary:
                summaries.append(summary)

        content = _clean(" ".join(summaries)) or feed_description or ""
        raw_hash = raw_hash or hashlib.sha256(body).hexdigest()
        return RSSFeedDocument(
            requested_url=result.requested_url,
            final_url=result.url,
            title=feed_title,
            description=feed_description,
            published_at=None,
            content=content,
            links=links,
            content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            raw_html_sha256=raw_hash,
            http_status=int(result.status_code),
            content_type=content_type,
            entries=entries,
            raw_html_ref=raw_ref,
            response_headers=self._safe_response_headers(result.headers),
        )

    @staticmethod
    def _header(headers: dict[str, str], name: str) -> str | None:
        return next((str(v) for k, v in headers.items() if k.lower() == name), None)

    @staticmethod
    def _safe_response_headers(headers: dict[str, str]) -> dict[str, str]:
        excluded = {
            "set-cookie", "set-cookie2", "authorization", "proxy-authorization",
            "www-authenticate", "proxy-authenticate",
        }
        return {
            str(key).lower(): str(value)
            for key, value in headers.items()
            if str(key).lower() not in excluded
        }

    @staticmethod
    def _meta(tree: Any, *names: str) -> str | None:
        wanted = {n.lower() for n in names}
        for node in tree.xpath("//meta[@name or @property]"):
            key = (node.get("name") or node.get("property") or "").lower()
            if key in wanted:
                value = _clean(node.get("content"))
                if value:
                    return value
        return None

    def _metadata(self, parser: Any, tree: Any, base_url: str) -> dict[str, str | None]:
        title_node = parser.css_first("title")
        html_node = parser.css_first("html")
        canonical_node = parser.css_first('link[rel~="canonical"]')
        time_nodes = tree.xpath("//time[@datetime]")
        published = self._meta(tree, "article:published_time", "datePublished",
                               "pubdate", "publish-date")
        modified = self._meta(tree, "article:modified_time", "dateModified",
                              "last-modified")
        if not published:
            for node in time_nodes:
                if "published" in (node.get("class") or "").lower():
                    published = _clean(node.get("datetime"))
                    break
        if not modified:
            for node in time_nodes:
                if "modified" in (node.get("class") or "").lower():
                    modified = _clean(node.get("datetime"))
                    break
        canonical = None
        if canonical_node and canonical_node.attributes.get("href"):
            canonical = urljoin(base_url, canonical_node.attributes["href"])
        structured = self._structured_from_tree(tree)
        return {
            "title": self._meta(tree, "og:title", "twitter:title") or
                     (_clean(title_node.text()) if title_node else None) or structured.get("title"),
            "description": self._meta(tree, "description", "og:description",
                                      "twitter:description") or structured.get("description"),
            "author": self._meta(tree, "author", "article:author") or structured.get("author"),
            "published_at": published or structured.get("published_at"),
            "modified_at": modified or structured.get("modified_at"),
            "language": (html_node.attributes.get("lang") if html_node else None),
            "canonical": canonical,
        }

    @staticmethod
    def _structured_from_tree(tree: Any) -> dict[str, str | None]:
        """Use common Article JSON-LD fields as fallback metadata."""
        def walk(value: Any):
            if isinstance(value, dict):
                yield value
                for child in value.values():
                    yield from walk(child)
            elif isinstance(value, list):
                for child in value:
                    yield from walk(child)

        for script in tree.xpath("//script[@type='application/ld+json']/text()"):
            try:
                payload = json.loads(script)
            except (TypeError, ValueError):
                continue
            for item in walk(payload):
                types = item.get("@type", [])
                if isinstance(types, str):
                    types = [types]
                if not any(str(t).lower() in {"article", "newsarticle", "blogposting"} for t in types):
                    continue
                author = item.get("author")
                if isinstance(author, list):
                    author = author[0] if author else None
                if isinstance(author, dict):
                    author = author.get("name")
                return {
                    "title": _clean(item.get("headline") or item.get("name")),
                    "description": _clean(item.get("description")),
                    "author": _clean(author) if isinstance(author, str) else None,
                    "published_at": _clean(item.get("datePublished")),
                    "modified_at": _clean(item.get("dateModified")),
                }
        return {"title": None, "description": None, "author": None,
                "published_at": None, "modified_at": None}

    @staticmethod
    def _fallback_text(tree: Any) -> str:
        for node in tree.xpath("//script|//style|//nav|//footer|//header|//aside"):
            node.drop_tree()
        main = tree.xpath("//main|//article")
        node = main[0] if main else tree
        return _clean(" ".join(node.itertext())) or ""

    @staticmethod
    def _headings(parser: Any) -> list[dict[str, str]]:
        result = []
        for level in range(1, 7):
            for node in parser.css(f"h{level}"):
                text = _clean(node.text())
                if text:
                    result.append({"level": str(level), "text": text})
        return result

    @staticmethod
    def _links(parser: Any, base_url: str) -> list[dict[str, str | None]]:
        found, seen = [], set()
        base_host = urlsplit(base_url).hostname
        for node in parser.css("a[href]"):
            href = node.attributes.get("href", "").strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            absolute = urldefrag(urljoin(base_url, href))[0]
            parts = urlsplit(absolute)
            if parts.scheme not in ("http", "https") or not parts.hostname or absolute in seen:
                continue
            seen.add(absolute)
            found.append({
                "url": absolute, "text": _clean(node.text()),
                "rel": node.attributes.get("rel"),
                "scope": "internal" if parts.hostname == base_host else "external",
            })
        return found

    @staticmethod
    def _structured(markup: str, base_url: str) -> dict[str, Any]:
        try:
            data = extruct.extract(markup, base_url=base_url,
                                   syntaxes=["json-ld", "microdata", "opengraph",
                                             "rdfa", "microformat"])
            return _safe_json(data)
        except Exception:
            # Malformed embedded metadata must not discard the page itself.
            return {}

    def _preserve_raw(self, body: bytes, digest: str, *, extension: str = "html") -> str | None:
        if self.raw_store is None:
            return None
        target = self.raw_store / digest[:2] / f"{digest}.{extension}.gz"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            payload = gzip.compress(body, mtime=0)
            fd, temporary = tempfile.mkstemp(prefix=f".{digest}.", dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, target)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return str(target)
