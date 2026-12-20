"""Append-only metadata ledger for crypto source discovery.

The ledger stores URL metadata and provenance only; never HTML, response bodies,
credentials, or API keys. Each line is an immutable event. Queue state is derived
by replaying events and deduplicating on canonical URL.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
_SENSITIVE_KEYS = {"access_token", "api_key", "apikey", "auth", "key", "password", "secret", "token"}
_TRACKING_PREFIXES = ("utm_",)


def canonicalise_url(value: str | None) -> str | None:
    """Return a stable HTTPS URL key, stripping fragments and tracking parameters."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme.lower() != "https" or not parts.hostname:
            return None
        if parts.username or parts.password or parts.port not in (None, 443):
            return None
        host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        if not host or not re.fullmatch(r"[a-z0-9.-]+", host):
            return None
        query = []
        for key, item in parse_qsl(parts.query, keep_blank_values=True):
            lowered = key.lower()
            if lowered in _SENSITIVE_KEYS or lowered in _TRACKING_KEYS or lowered.startswith(_TRACKING_PREFIXES):
                continue
            query.append((key, item))
        path = parts.path or "/"
        if path != "/":
            path = path.rstrip("/") or "/"
        return urlunsplit(("https", host, path, urlencode(query, doseq=True), ""))
    except (UnicodeError, ValueError):
        return None


def _safe_text(value: object, limit: int = 2000) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] if value else None


def _event_id(event: dict) -> str:
    stable = {key: event.get(key) for key in (
        "event_type", "run_id", "run_attempt", "publisher", "url_key",
        "result_position", "status", "discovered_by", "parent_url", "depth",
        "source_domain", "query", "provider",
    )}
    encoded = json.dumps(stable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _event(event_type: str, *, run_id: str, run_attempt: str | int,
           publisher: str, url: str | None, observed_at: str,
           **metadata: object) -> dict | None:
    key = canonicalise_url(url)
    if not key and event_type not in {"brave_result", "search_result"}:
        return None
    safe_rejected_url = None
    if not key and event_type in {"brave_result", "search_result"} and isinstance(url, str):
        try:
            parts = urlsplit(url.strip())
            if parts.scheme.lower() == "http" and parts.hostname and not parts.username and not parts.password:
                safe_rejected_url = urlunsplit(("http", parts.hostname.lower(), parts.path or "/", "", ""))
        except ValueError:
            pass
    event = {
        "schema_version": 1,
        "event_type": event_type,
        "event_id": "",
        "observed_at": observed_at,
        "run_id": str(run_id),
        "run_attempt": str(run_attempt),
        "publisher": _safe_text(publisher, 200) or "unknown",
        "url": key or safe_rejected_url,
        "url_key": key,
    }
    for name in ("title", "description", "discovered_by", "parent_url",
                 "source_domain", "depth", "published", "author",
                 "result_position", "decision", "reason", "status", "error", "query", "search_count_requested", "provider", "acquisition_method", "event_index"):
        value = metadata.get(name)
        if isinstance(value, str):
            cleaned = _safe_text(value, 2000)
            if cleaned is not None:
                event[name] = cleaned
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            event[name] = value
    event["event_id"] = _event_id(event)
    return event




def search_result_events(report: dict, *, run_id: str, run_attempt: str | int = 1) -> list[dict]:
    """Create one immutable provenance event for every provider result, accepted or rejected."""
    observed_at = _safe_text(report.get("created_at"), 80) or datetime.now(timezone.utc).isoformat()
    events: list[dict] = []
    for source in report.get("sources", []):
        if not isinstance(source, dict):
            continue
        publisher = source.get("name") or source.get("publisher_domain") or "unknown"
        discovery = source.get("discovery") or {}
        for result in discovery.get("search_results", []):
            if not isinstance(result, dict):
                continue
            event = _event(
                "search_result", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=result.get("url"), observed_at=observed_at,
                title=result.get("title"), description=result.get("description"),
                result_position=result.get("result_position"),
                decision=result.get("decision"), reason=result.get("reason"),
                source_domain=discovery.get("source_domain"),
                query=discovery.get("query"),
                search_count_requested=discovery.get("search_count_requested"),
                provider="brave_web_search",
            )
            if event:
                events.append(event)
    return events


def acquisition_events(report: dict, *, run_id: str, run_attempt: str | int = 1) -> list[dict]:
    """Record each observed acquisition outcome, including failed and blocked attempts."""
    observed_at = _safe_text(report.get("created_at"), 80) or datetime.now(timezone.utc).isoformat()
    events: list[dict] = []
    for source in report.get("sources", []):
        if not isinstance(source, dict):
            continue
        publisher = source.get("name") or source.get("publisher_domain") or "unknown"
        discovery = source.get("discovery") or {}
        index = 0
        successful = (
            [(url, "html_page") for url in discovery.get("scraped_pages", [])]
            + [(url, "feed") for url in discovery.get("feed_urls", [])]
        )
        for url, method in successful:
            index += 1
            event = _event(
                "acquisition_attempt", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=url, observed_at=observed_at,
                status="acquired", acquisition_method=method, event_index=index, result_position=index,
            )
            if event:
                events.append(event)
        for error in discovery.get("errors", []):
            if not isinstance(error, dict):
                continue
            index += 1
            message = str(error.get("error") or "")
            lowered = message.lower()
            status = "deferred" if error.get("deferral") or "429" in lowered or "deferred" in lowered else (
                "blocked" if "403" in lowered or "robots_policy_denied" in lowered
                or ("access" in lowered and "restrict" in lowered) else "failed"
            )
            event = _event(
                "acquisition_attempt", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=error.get("url"), observed_at=observed_at,
                status=status, error=message,
                acquisition_method="http_acquisition", event_index=index, result_position=index,
            )
            if event:
                events.append(event)
    return events

def report_events(report: dict, *, run_id: str, run_attempt: str | int = 1) -> list[dict]:
    """Convert a saved trial report into immutable discovery/status events."""
    observed_at = _safe_text(report.get("created_at"), 80) or datetime.now(timezone.utc).isoformat()
    events: list[dict] = []
    for source in report.get("sources", []):
        if not isinstance(source, dict):
            continue
        publisher = source.get("name") or source.get("publisher_domain") or "unknown"
        discovery = source.get("discovery") or {}
        for result in discovery.get("search_results", []):
            if not isinstance(result, dict):
                continue
            event = _event(
                "brave_result", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=result.get("url"), observed_at=observed_at,
                title=result.get("title"), description=result.get("description"),
                result_position=result.get("result_position"),
                decision=result.get("decision"), reason=result.get("reason"),
                source_domain=discovery.get("source_domain"),
                query=discovery.get("query"),
                search_count_requested=discovery.get("search_count_requested"),
            )
            if event:
                events.append(event)
        for link in discovery.get("links", []):
            if not isinstance(link, dict):
                continue
            event = _event(
                "link_discovered", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=link.get("url"), observed_at=observed_at,
                title=link.get("title"), description=link.get("description"),
                discovered_by=link.get("discovered_by"),
                parent_url=canonicalise_url(link.get("parent_url")), source_domain=link.get("source_domain"),
                depth=link.get("depth"),
            )
            if event:
                events.append(event)
        for entry in discovery.get("feed_entries", []):
            if not isinstance(entry, dict):
                continue
            event = _event(
                "feed_entry_discovered", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=entry.get("url"), observed_at=observed_at,
                title=entry.get("title"), description=entry.get("summary"),
                published=entry.get("published"), author=entry.get("author"),
                discovered_by="feed",
                source_domain=discovery.get("source_domain"),
            )
            if event:
                events.append(event)
        for url in discovery.get("scraped_pages", []):
            event = _event(
                "link_status", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=url, observed_at=observed_at,
                status="acquired",
            )
            if event:
                events.append(event)
        for error in discovery.get("errors", []):
            if not isinstance(error, dict):
                continue
            message = str(error.get("error") or "")
            lowered = message.lower()
            status = "deferred" if error.get("deferral") or "429" in lowered else (
                "blocked" if "403" in lowered or "robots_policy_denied" in lowered else "failed"
            )
            event = _event(
                "link_status", run_id=run_id, run_attempt=run_attempt,
                publisher=publisher, url=error.get("url"), observed_at=observed_at,
                status=status, error=message,
            )
            if event:
                events.append(event)
    return events


def append_events(path: str | Path, events: list[dict]) -> int:
    """Append new event IDs only; reject malformed existing ledgers."""
    target = Path(path)
    existing_ids: set[str] = set()
    if target.exists():
        with target.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid link ledger JSON on line {line_number}") from exc
                if not isinstance(record, dict) or not isinstance(record.get("event_id"), str):
                    raise ValueError(f"Invalid link ledger event on line {line_number}")
                existing_ids.add(record["event_id"])
    pending = []
    seen_pending: set[str] = set()
    for event in events:
        if not isinstance(event, dict) or not event.get("event_id"):
            raise ValueError("Every ledger event must have an event_id")
        if event["event_id"] not in existing_ids and event["event_id"] not in seen_pending:
            pending.append(json.dumps(event, ensure_ascii=False, sort_keys=True))
            seen_pending.add(event["event_id"])
    if pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(pending) + "\n")
    return len(pending)


def _parse_published(value: str) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def queue_snapshot(path: str | Path, *, max_age_days: int | None = None) -> list[dict]:
    """Derive one current queue row per canonical URL from immutable events.

    When max_age_days is set, feed items with known publication dates older
    than the window are marked stale and excluded from acquisition.
    """
    target = Path(path)
    if not target.exists():
        return []
    rows: dict[str, dict] = {}
    with target.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid link ledger JSON on line {line_number}") from exc
            key = event.get("url_key")
            if not key or event.get("event_type") == "brave_result":
                continue
            row = rows.setdefault(key, {
                "url": key, "first_seen": event.get("observed_at"),
                "last_seen": event.get("observed_at"), "publishers": [],
                "titles": [], "descriptions": [], "source_domains": [],
                "published_dates": [], "discovery_methods": [], "event_types": [],
                "status": "discovered",
                "observations": 0,
            })
            row["last_seen"] = event.get("observed_at") or row["last_seen"]
            row["observations"] += 1
            if event.get("event_type") not in row["event_types"]:
                row["event_types"].append(event.get("event_type"))
            if event.get("source_domain") and event["source_domain"] not in row["source_domains"]:
                row["source_domains"].append(event["source_domain"])
            if event.get("description") and event["description"] not in row["descriptions"]:
                row["descriptions"].append(event["description"])
            if event.get("published") and event["published"] not in row["published_dates"]:
                row["published_dates"].append(event["published"])
            if event.get("publisher") and event["publisher"] not in row["publishers"]:
                row["publishers"].append(event["publisher"])
            if event.get("title") and event["title"] not in row["titles"]:
                row["titles"].append(event["title"])
            if event.get("discovered_by") and event["discovered_by"] not in row["discovery_methods"]:
                row["discovery_methods"].append(event["discovered_by"])
            if event.get("event_type") == "link_status":
                row["status"] = event.get("status", row["status"])
    if max_age_days is not None:
        if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or max_age_days < 0:
            raise ValueError("max_age_days must be a non-negative integer")
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        for row in rows.values():
            dates = [_parse_published(value) for value in row["published_dates"]]
            known_dates = [value for value in dates if value is not None]
            if row["status"] == "discovered" and known_dates and max(known_dates) < cutoff:
                row["status"] = "stale"
    return sorted(rows.values(), key=lambda row: (row["status"] != "discovered", row["first_seen"] or "", row["url"]))


def blacklist_snapshot(path: str | Path, *, review_after_days: int = 30,
                       now: datetime | None = None) -> list[dict]:
    """Derive a temporary, domain-scoped URL blacklist from rejected navigation results.

    Only canonical HTTPS URLs explicitly rejected as navigation candidates are
    blacklisted. Off-domain, duplicate, malformed, access-denied and rate-limited
    results are not treated as useless content. Entries become review-due after
    the configured period and then stop suppressing discovery.
    """
    if isinstance(review_after_days, bool) or not isinstance(review_after_days, int) or review_after_days < 1:
        raise ValueError("review_after_days must be a positive integer")
    target = Path(path)
    if not target.exists():
        return []
    current = now or datetime.now(timezone.utc)
    rows: dict[str, dict] = {}
    with target.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid link ledger JSON on line {line_number}") from exc
            if (event.get("event_type") != "brave_result"
                    or event.get("decision") != "rejected"
                    or event.get("reason") != "navigation_candidate"):
                continue
            key = canonicalise_url(event.get("url"))
            observed = _parse_published(event.get("observed_at"))
            if not key or observed is None:
                continue
            host = urlsplit(key).hostname or ""
            row = rows.setdefault(key, {
                "url": key, "domain": host, "first_seen": observed.isoformat(),
                "last_seen": observed.isoformat(), "occurrences": 0,
            })
            row["occurrences"] += 1
            if observed < datetime.fromisoformat(row["first_seen"]):
                row["first_seen"] = observed.isoformat()
            if observed > datetime.fromisoformat(row["last_seen"]):
                row["last_seen"] = observed.isoformat()
    result = []
    for row in rows.values():
        last_seen = datetime.fromisoformat(row["last_seen"])
        review_at = last_seen + timedelta(days=review_after_days)
        result.append({
            **row,
            "review_at": review_at.isoformat(),
            "status": "active" if current < review_at else "review_due",
        })
    return sorted(result, key=lambda row: (row["domain"], row["url"]))
