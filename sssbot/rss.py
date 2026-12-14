"""Safe, source-aware RSS/Atom acquisition for SSSBOT."""
from __future__ import annotations

import calendar
import hashlib
import ipaddress
import json
import sqlite3
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import feedparser
from lxml import etree

from .domain_manager import AcquisitionDeferred, DomainManager
from .http_engine import HTTPXTransport, HTTPStatusError, HTTPTransportError, UnsafeURL


class FeedSafetyError(ValueError):
    """Feed URL or response rejected by safety controls."""


def _validate_url(url: str, require_https: bool = True) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise FeedSafetyError(f"Malformed URL: {exc}") from exc
    schemes = ("https",) if require_https else ("https", "http")
    if parsed.scheme.lower() not in schemes:
        raise FeedSafetyError("Only allowed HTTP(S) feed URLs are accepted")
    if not parsed.hostname or parsed.username or parsed.password:
        raise FeedSafetyError("URL must have a hostname and no embedded credentials")
    if port not in (None, 80, 443):
        raise FeedSafetyError("Non-standard ports are blocked")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise FeedSafetyError("Local hostnames are blocked")
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(record[4][0])
                for record in socket.getaddrinfo(
                    host, port or (443 if parsed.scheme.lower() == "https" else 80),
                    type=socket.SOCK_STREAM,
                )
            }
        except OSError as exc:
            raise FeedSafetyError(f"Hostname resolution failed: {exc}") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise FeedSafetyError("URL resolves to non-public or reserved IP address")
    return url


def _get_bytes(
    url: str, *, timeout: int, max_bytes: int, max_redirects: int,
    require_https: bool, state_path: str | None = None,
    domain_policy: dict[str, Any] | None = None,
    allowed_redirect_hosts: list[str] | tuple[str, ...] | None = None,
    response_metadata: dict[str, Any] | None = None,
) -> tuple[bytes, str]:
    """Fetch RSS using the shared HTTP Engine and its cache/domain controls."""
    _validate_url(url, require_https=require_https)
    manager = DomainManager(state_path or ".sssbot_rss_state.sqlite", domain_policy)
    try:
        with HTTPXTransport(
            manager,
            timeout=timeout,
            connect_timeout=min(timeout, 5),
            max_bytes=max_bytes,
            max_redirects=max_redirects,
            require_https=require_https,
            domain_policy=domain_policy,
            allowed_redirect_hosts=allowed_redirect_hosts,
        ) as transport:
            result = transport.get(url)
            if response_metadata is not None:
                selected = ("etag", "last-modified", "content-type", "content-length", "cache-control", "expires", "date", "vary")
                response_metadata.update({
                    "requested_url": result.requested_url, "final_url": result.url,
                    "http_status": result.status_code,
                    "headers": {key: result.headers[key] for key in selected if key in result.headers},
                    "from_cache": bool(result.from_cache),
                    "retrieved_at": datetime.now(timezone.utc).isoformat(),
                })
            return result.body, result.url
    except AcquisitionDeferred:
        raise
    except HTTPStatusError as exc:
        raise FeedSafetyError(f"HTTP {exc.status_code} from {exc.url}") from exc
    except (HTTPTransportError, UnsafeURL, OSError, ValueError) as exc:
        raise FeedSafetyError(f"Feed acquisition failed: {exc}") from exc


def _feedparser_result_from_channel(channel):
    """Rebuild a minimal RSS document from a recovered channel subtree."""
    rss = etree.Element("rss", version="2.0")
    rss.append(etree.fromstring(etree.tostring(channel, encoding="utf-8")))
    return feedparser.parse(etree.tostring(rss, encoding="utf-8", xml_declaration=True))


def parse_feed_payload(body: bytes):
    """Parse RSS/Atom, with bounded local recovery for malformed publisher XML.

    Recovery never resolves entities or accesses the network. The HTML-parser
    fallback is deliberately limited to extracting a channel subtree; it does
    not fetch linked resources or treat the feed as executable markup.
    """
    parsed = feedparser.parse(body)
    if not parsed.bozo or parsed.entries:
        return parsed

    xml_parser = etree.XMLParser(
        recover=True, resolve_entities=False, no_network=True,
        huge_tree=False, remove_comments=True,
    )
    try:
        root = etree.fromstring(body, parser=xml_parser)
        if root is not None:
            recovered = feedparser.parse(
                etree.tostring(root, encoding="utf-8", xml_declaration=True)
            )
            if recovered.entries:
                return recovered
            channel = next(
                (node for node in root.iter()
                 if etree.QName(node).localname.lower() == "channel"),
                None,
            )
            if channel is not None:
                recovered = _feedparser_result_from_channel(channel)
                if recovered.entries:
                    return recovered
    except (etree.XMLSyntaxError, ValueError, TypeError):
        pass

    # Recover recognised sibling <item> nodes when malformed markup inside
    # one item causes XML recovery to discard other otherwise valid entries.
    # The HTML parser is inert: no entities, scripts, or remote resources are
    # resolved. Only nodes explicitly named <item> are rebuilt into RSS.
    try:
        from lxml import html as lxml_html

        html_parser = lxml_html.HTMLParser(
            recover=True, no_network=True, remove_comments=True,
        )
        document = lxml_html.fromstring(body, parser=html_parser)
        channel = next(
            (node for node in document.iter()
             if isinstance(node.tag, str)
             and etree.QName(node).localname.lower() == "channel"),
            None,
        )
        if channel is not None:
            item_nodes = [
                node for node in channel.iter()
                if node is not channel and isinstance(node.tag, str)
                and etree.QName(node).localname.lower() == "item"
            ]
            if item_nodes:
                rss = etree.Element("rss", version="2.0")
                rebuilt_channel = etree.SubElement(rss, "channel")
                title_node = next(
                    (node for node in channel if isinstance(node.tag, str)
                     and etree.QName(node).localname.lower() == "title"),
                    None,
                )
                if title_node is not None:
                    etree.SubElement(rebuilt_channel, "title").text = "".join(title_node.itertext()).strip()
                for item_node in item_nodes:
                    serialised = etree.tostring(item_node, encoding="utf-8", method="xml")
                    rebuilt_item = etree.fromstring(
                        serialised,
                        parser=etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False),
                    )
                    rebuilt_channel.append(rebuilt_item)
                recovered = feedparser.parse(
                    etree.tostring(rss, encoding="utf-8", xml_declaration=True)
                )
                if recovered.entries:
                    return recovered
    except (etree.XMLSyntaxError, ValueError, TypeError):
        pass

    # Some feeds contain broken markup inside otherwise recognisable RSS.
    # HTML's error-correcting parser can retain item boundaries where the XML
    # parser discards the malformed channel. Rebuild only from a channel node.
    try:
        from lxml import html as lxml_html

        html_parser = lxml_html.HTMLParser(
            recover=True, no_network=True, remove_comments=True,
        )
        document = lxml_html.fromstring(body, parser=html_parser)
        channel = next(
            (node for node in document.iter()
             if isinstance(node.tag, str)
             and etree.QName(node).localname.lower() == "channel"),
            None,
        )
        if channel is not None:
            recovered = _feedparser_result_from_channel(channel)
            if recovered.entries:
                return recovered
    except (etree.XMLSyntaxError, ValueError, TypeError):
        pass
    return parsed


def _extract_feed_article_body(entry: dict[str, Any], *, max_chars: int = 100_000) -> str | None:
    """Extract a full-text body supplied by RSS content:encoded or Atom content.

    Summary/description fields are deliberately not treated as article bodies.
    """
    blocks = entry.get("content") or []
    if isinstance(blocks, dict):
        blocks = [blocks]
    for block in blocks:
        if not isinstance(block, dict):
            continue
        value = block.get("value")
        if not isinstance(value, str) or not value.strip():
            continue
        media_type = str(block.get("type") or "").lower()
        try:
            if "html" in media_type or "<" in value:
                from lxml import html as lxml_html

                node = lxml_html.fragment_fromstring(value, create_parent="div")
                for unwanted in node.xpath(".//script|.//style|.//noscript"):
                    unwanted.drop_tree()
                text = " ".join(" ".join(node.itertext()).split())
            else:
                text = " ".join(value.split())
        except (ValueError, TypeError):
            text = " ".join(value.split())
        if text:
            return text[:max_chars]
    return None



def _json_safe(value: Any, *, depth: int = 0) -> Any:
    """Convert feedparser values to bounded JSON-safe data."""
    if depth > 12:
        return "[maximum nesting depth reached]"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value[:200_000] if isinstance(value, str) else value
    if isinstance(value, bytes):
        return value[:16_384].decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth=depth + 1) for item in value[:500]]
    if isinstance(value, dict):
        return {str(key)[:200]: _json_safe(item, depth=depth + 1) for key, item in list(value.items())[:500]}
    if hasattr(value, "tm_year") and hasattr(value, "tm_mon"):
        try:
            return datetime(*value[:6], tzinfo=timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError):
            return str(value)
    return str(value)[:2_000]


def _entry_metadata(entry: dict[str, Any]) -> dict[str, Any]:
    authors = entry.get("authors") or ([entry["author_detail"]] if entry.get("author_detail") else [])
    if not authors and entry.get("author"):
        authors = [{"name": entry.get("author")}]
    normalised_authors = []
    for author in authors if isinstance(authors, list) else [authors]:
        if isinstance(author, dict):
            normalised_authors.append({"name": author.get("name"), "email": author.get("email"), "uri": author.get("href") or author.get("uri")})
        else:
            normalised_authors.append({"name": str(author), "email": None, "uri": None})
    links = {"alternate": [], "related": [], "comments": [], "other": []}
    for link in entry.get("links") or []:
        if isinstance(link, dict):
            rel = str(link.get("rel") or "alternate").lower()
            record = {key: link.get(key) for key in ("href", "type", "title", "hreflang", "length")}
            record["rel"] = rel
            links[rel if rel in ("alternate", "related", "comments") else "other"].append(record)
    categories = []
    for category in entry.get("tags") or []:
        if isinstance(category, dict):
            categories.append({key: category.get(key) for key in ("term", "scheme", "label")})
        else:
            categories.append({"term": str(category), "scheme": None, "label": None})
    enclosures = []
    for enclosure in entry.get("enclosures") or []:
        if isinstance(enclosure, dict):
            enclosures.append({"href": enclosure.get("href") or enclosure.get("url"), "type": enclosure.get("type"), "length": enclosure.get("length")})
    media = {key: _json_safe(entry[key]) for key in (
        "image", "media_thumbnail", "media_content", "media_credit", "media_description",
        "media_keywords", "media_player", "media_rating", "media_restriction", "media_text", "media_title"
    ) if key in entry}
    return {
        "identity": {"guid": entry.get("id"), "atom_id": entry.get("id") if entry.get("id") and not entry.get("guidislink") else None, "id_is_permalink": entry.get("guidislink")},
        "authors": normalised_authors,
        "dates": {key: _json_safe(entry.get(key)) for key in ("published", "updated", "created", "published_parsed", "updated_parsed")},
        "categories": categories, "links": links, "enclosures": enclosures, "media": media,
        "rights": {key: entry.get(key) for key in ("rights", "license", "copyright")},
        "language": entry.get("language"),
        "comments": {"url": entry.get("comments"), "count": entry.get("comment_count")},
        "raw_entry": _json_safe(dict(entry)),
    }


def stable_entry_id(entry: dict[str, Any], feed_url: str) -> str:
    identity = entry.get("id") or entry.get("link") or (
        str(entry.get("title", "")) + str(entry.get("published", ""))
    )
    return hashlib.sha256(
        (feed_url + "|" + str(identity)).encode("utf-8", "replace")
    ).hexdigest()


def collect_feed(feed: dict[str, Any], defaults: dict[str, Any]) -> list[dict[str, Any]]:
    name, url = feed.get("name") or feed.get("url"), feed.get("url", "")
    require_https = bool(defaults.get("require_https", True))
    timeout = int(defaults.get("timeout_seconds", 12))
    max_bytes = int(defaults.get("max_response_bytes", 2_000_000))
    max_entries = int(defaults.get("max_entries_per_feed", 50))
    max_redirects = int(defaults.get("max_redirects", 4))
    if not url:
        raise FeedSafetyError("Feed URL is required")
    if timeout < 1 or max_bytes < 1 or max_entries < 1 or max_redirects < 0:
        raise FeedSafetyError("Limits must be positive (redirects may be zero)")
    response_metadata: dict[str, Any] = {}
    body, final_url = _get_bytes(
        url, timeout=timeout, max_bytes=max_bytes,
        max_redirects=max_redirects, require_https=require_https,
        state_path=defaults.get("state_db"),
        domain_policy={**defaults.get("domain_policy", {}), **feed.get("domain_policy", {})},
        allowed_redirect_hosts=feed.get("allowed_redirect_hosts"),
        response_metadata=response_metadata,
    )
    parsed = parse_feed_payload(body)
    if parsed.bozo and not parsed.entries:
        raise FeedSafetyError(f"Feed parse failed: {parsed.bozo_exception}")
    collected_at, results, seen = datetime.now(timezone.utc).isoformat(), [], set()
    def _published_epoch(entry: dict[str, Any]) -> int:
        value = entry.get("published_parsed") or entry.get("updated_parsed")
        try:
            return calendar.timegm(value) if value else 0
        except (TypeError, ValueError, OverflowError):
            return 0

    ordered_entries = sorted(parsed.entries, key=_published_epoch, reverse=True)
    for entry in ordered_entries[:max_entries]:
        link, title = entry.get("link"), entry.get("title", "")
        identity = entry.get("id") or link or (
            title + str(entry.get("published", ""))
        )
        if str(identity) in seen:
            continue
        seen.add(str(identity))
        article_body = _extract_feed_article_body(entry)
        metadata = _entry_metadata(entry)
        feed_metadata = {
            "title": parsed.feed.get("title"), "subtitle": parsed.feed.get("subtitle"),
            "description": parsed.feed.get("subtitle") or parsed.feed.get("description"),
            "language": parsed.feed.get("language"), "link": parsed.feed.get("link"),
            "author": _json_safe(parsed.feed.get("author_detail") or parsed.feed.get("author")),
            "image": _json_safe(parsed.feed.get("image")), "logo": parsed.feed.get("logo"),
            "rights": parsed.feed.get("rights"), "generator": parsed.feed.get("generator"),
            "updated": parsed.feed.get("updated"), "raw_feed": _json_safe(dict(parsed.feed)),
        }
        results.append({
            "source_type": "rss_atom",
            "feed_name": name,
            "feed_url": final_url,
            "configured_feed_url": url,
            "final_feed_url": final_url,
            "feed_title": parsed.feed.get("title"),
            "feed_metadata": feed_metadata,
            "feed_http_response": _json_safe(response_metadata),
            "metadata": metadata,
            "raw_entry": metadata["raw_entry"],
            "title": title,
            "url": link,
            "author": entry.get("author"),
            "authors": metadata["authors"],
            "published": entry.get("published"),
            "updated": entry.get("updated"),
            "summary": entry.get("summary"),
            "categories": metadata["categories"],
            "links": metadata["links"],
            "enclosures": metadata["enclosures"],
            "media": metadata["media"],
            "rights": metadata["rights"],
            "language": entry.get("language"),
            "tags": feed.get("tags", []),
            "entry_id": hashlib.sha256(
                (final_url + "|" + str(identity)).encode("utf-8", "replace")
            ).hexdigest(),
            "collected_at": collected_at,
            "article_body": article_body,
            "body_source": "rss_content" if article_body else None,
            "body_status": "available" if article_body else "pending_article_fetch",
            "content_fetched": bool(article_body),
        })
    return results


def _unseen_with_state(items: list[dict[str, Any]], state_path: str | None) -> list[dict[str, Any]]:
    """Return items not yet recorded in the RSS seen-entry state."""
    if not state_path:
        return items
    path = Path(state_path).expanduser()
    if not path.exists():
        return items
    entry_ids = list(dict.fromkeys(item["entry_id"] for item in items))
    if not entry_ids:
        return []
    seen: set[str] = set()
    # Stay below SQLite's conservative 999-variable limit and only inspect IDs
    # present in this collection batch, rather than loading the full history.
    with sqlite3.connect(path) as db:
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='seen_entries'"
        ).fetchone()
        if not table:
            return items
        for offset in range(0, len(entry_ids), 500):
            batch = entry_ids[offset:offset + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = db.execute(
                f"SELECT entry_id FROM seen_entries WHERE entry_id IN ({placeholders})",
                batch,
            )
            seen.update(row[0] for row in rows)
    return [item for item in items if item["entry_id"] not in seen]


def _dedupe_with_state(items: list[dict[str, Any]], state_path: str | None) -> list[dict[str, Any]]:
    if not state_path:
        return items
    path = Path(state_path).expanduser()
    if path.parent != Path("."):
        path.parent.mkdir(parents=True, exist_ok=True)
    fresh, now = [], datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS seen_entries (
            entry_id TEXT PRIMARY KEY, first_seen TEXT NOT NULL, feed_name TEXT
        )""")
        for item in items:
            cursor = db.execute(
                "INSERT OR IGNORE INTO seen_entries(entry_id, first_seen, feed_name) VALUES (?, ?, ?)",
                (item["entry_id"], now, item.get("feed_name")),
            )
            if cursor.rowcount == 1:
                fresh.append(item)
        db.commit()
    return fresh


def collect_feed_results(config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect enabled feeds and retain a machine-readable outcome for each feed."""
    defaults, feeds = config.get("defaults", {}), config.get("feeds", [])
    items: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    for feed in feeds:
        name = feed.get("name") or feed.get("url") or "unnamed feed"
        if not feed.get("enabled", True):
            outcomes.append({"feed": name, "status": "disabled", "items": 0})
            continue
        try:
            collected = collect_feed(feed, defaults)
            items.extend(collected)
            outcomes.append({"feed": name, "status": "success", "items": len(collected)})
        except AcquisitionDeferred as exc:
            outcomes.append({"feed": name, "status": "deferred", "items": 0, "error": str(exc)})
            print(f"[SSSBOT DEFERRED] {name}: {exc}", file=sys.stderr)
        except Exception as exc:
            outcomes.append({"feed": name, "status": "failed", "items": 0, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[SSSBOT RSS] {name}: {exc}", file=sys.stderr)
    return items, outcomes


def collect_enabled_feeds(config: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Backward-compatible collector returning records and non-success count."""
    items, outcomes = collect_feed_results(config)
    failures = sum(outcome["status"] in ("deferred", "failed") for outcome in outcomes)
    return items, failures


def emit_new_items_with_outcomes(
    config: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    items, outcomes = collect_feed_results(config)
    failures = sum(outcome["status"] in ("deferred", "failed") for outcome in outcomes)
    try:
        fresh = _dedupe_with_state(
            items, config.get("defaults", {}).get("state_db", ".sssbot_rss_state.sqlite")
        )
    except Exception as exc:
        print(f"[SSSBOT RSS] Persistent dedupe state failed: {exc}", file=sys.stderr)
        return [], outcomes, failures + 1
    return fresh, outcomes, failures


def emit_new_items(config: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Backward-compatible collector returning records and a failure count."""
    fresh, _outcomes, failures = emit_new_items_with_outcomes(config)
    return fresh, failures


def run(config: dict[str, Any]) -> int:
    fresh, outcomes, failures = emit_new_items_with_outcomes(config)
    for item in fresh:
        print(json.dumps(item, ensure_ascii=False))
    print(json.dumps({"feed_outcomes": outcomes, "feed_failures": failures}), file=sys.stderr)
    return 1 if failures else 0
