"""Manual, bounded web-scraper trial runner for GitHub Actions."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from sssbot.domain_manager import AcquisitionDeferred, DomainManager
from sssbot.html_scraper import HTMLScraper
from sssbot.http_engine import HTTPStatusError, HTTPXTransport
from sssbot.link_ledger import (
    acquisition_events, append_events, report_events, search_result_events,
)
from sssbot.source_discovery import BraveSourceSearch, SourceDiscovery, normalise_domain

USER_AGENT = "SSSBOT/1.0 (+https://github.com/jamesiswfh/super-scraper-beta; responsible research acquisition)"


class RequestGovernanceTransport:
    """Wait only for the scraper's own minimum-interval gate, never publisher cooldowns."""

    def __init__(self, transport, sleeper=None):
        self.transport = transport
        self.sleeper = sleeper or time.sleep
        self.waits: list[dict] = []

    def get(self, url: str):
        try:
            return self.transport.get(url)
        except AcquisitionDeferred as exc:
            if (exc.cooldown_source != "minimum_request_interval"
                    or not exc.cooldown_seconds or exc.cooldown_seconds < 1):
                raise
            # Add a small scheduling margin; the request gate itself remains authoritative.
            wait_seconds = float(exc.cooldown_seconds) + 0.25
            self.sleeper(wait_seconds)
            self.waits.append({"url": url, "seconds": wait_seconds,
                               "reason": "minimum_request_interval"})
            # Retry once only. Any further deferral is returned to discovery unchanged.
            return self.transport.get(url)


def validate_request(source_url: str, mode: str, search_count: str | int,
                     scrape_limit: str | int, max_depth: str | int,
                     request_delay: str | int) -> dict:
    if not isinstance(source_url, str) or not source_url or any(ord(c) < 32 or ord(c) == 127 for c in source_url):
        raise ValueError("source_url is required and must not contain control characters")
    source_url = source_url.strip()
    # Treat a bare hostname or hostname/path as HTTPS by default.
    # An explicitly supplied non-HTTPS scheme remains invalid.
    if "://" not in source_url:
        source_url = f"https://{source_url}"
    try:
        parts = urlsplit(source_url)
        port = parts.port
    except ValueError as exc:
        raise ValueError("source_url is malformed") from exc
    if (parts.scheme.lower() != "https" or not parts.hostname or parts.username
            or parts.password or port not in (None, 443) or parts.fragment):
        raise ValueError("source_url must be an HTTPS address (HTTPS is added when omitted), without credentials, non-standard port or fragment")
    domain = normalise_domain(parts.hostname)
    source_url = parts.geturl()
    if mode not in {"exact_url", "domain_search", "both"}:
        raise ValueError("mode must be exact_url, domain_search or both")
    count, limit, depth, delay = map(int, (search_count, scrape_limit, max_depth, request_delay))
    if count not in {1, 5, 10, 20}:
        raise ValueError("search_count must be 1, 5, 10 or 20")
    if limit not in {1, 2, 3}:
        raise ValueError("scrape_limit must be 1, 2 or 3")
    if depth not in {0, 1}:
        raise ValueError("max_depth must be 0 or 1")
    if delay not in {5, 10, 15, 30}:
        raise ValueError("request_delay must be 5, 10, 15 or 30 seconds")
    return {"source_url": source_url, "domain": domain, "mode": mode,
            "search_count": count, "scrape_limit": limit,
            "max_depth": depth, "request_delay": delay}


def main() -> int:
    try:
        cfg = validate_request(
            os.environ.get("SOURCE_URL", ""), os.environ.get("DISCOVERY_MODE", "exact_url"),
            os.environ.get("BRAVE_RESULT_COUNT", "5"), os.environ.get("SCRAPE_LIMIT", "1"),
            os.environ.get("MAX_DEPTH", "0"), os.environ.get("REQUEST_DELAY_SECONDS", "10"),
        )
        if cfg["mode"] != "exact_url" and not os.environ.get("BRAVE_SEARCH_API_KEY", "").strip():
            raise ValueError("BRAVE_SEARCH_API_KEY is required for domain_search and both modes")
    except (TypeError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2

    private_root = Path(os.environ.get("PRIVATE_DATA_ROOT", "private-data"))
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    now = datetime.now(timezone.utc)
    run_key = f"run-{run_id}-attempt-{attempt}"
    date_key = now.strftime("%Y-%m-%d")
    research_dir = private_root / "research/crypto/source-trials" / date_key / run_key
    raw_dir = private_root / "research/crypto/archive/raw" / f"{run_id}-attempt-{attempt}" / cfg["domain"]
    state_db = private_root / "state/crypto/sssbot_domains.sqlite"
    ledger_path = research_dir / "discovered-links.jsonl"
    search_ledger_path = research_dir / "search-results.jsonl"
    acquisition_ledger_path = research_dir / "acquisition-events.jsonl"
    research_dir.mkdir(parents=True, exist_ok=True)
    state_db.parent.mkdir(parents=True, exist_ok=True)

    policy = {
        "minimum_interval_seconds": cfg["request_delay"],
        "maximum_requests_per_hour": 10,
        "request_lease_seconds": 90,
        "backoff_base_seconds": 900,
        "backoff_max_seconds": 86400,
    }
    manager = DomainManager(state_db, policy)
    robots_cache: dict[str, dict] = {}
    robots_audit: list[dict] = []

    with HTTPXTransport(
        manager, timeout=15, connect_timeout=5, max_bytes=10 * 1024 * 1024,
        max_redirects=4, require_https=True, domain_policy=policy,
        allowed_redirect_hosts=[cfg["domain"]], user_agent=USER_AGENT,
    ) as transport:
        governed_transport = RequestGovernanceTransport(transport)

        class RobotsCheckedTransport:
            def get(self, url):
                return governed_transport.get(url)

        def robots_allowed(url: str) -> bool:
            robots_url = f"https://{cfg['domain']}/robots.txt"
            if robots_url not in robots_cache:
                parser = RobotFileParser()
                parser.set_url(robots_url)
                try:
                    response = governed_transport.get(robots_url)
                    parser.parse(response.text.splitlines())
                    robots_cache[robots_url] = {"parser": parser, "status": response.status_code}
                except AcquisitionDeferred as exc:
                    # A governance deferral means robots.txt was not retrieved.
                    # Preserve that distinction; never turn it into a policy denial.
                    robots_audit.append({
                        "url": url, "robots_url": robots_url, "status": None,
                        "allowed": None, "outcome": "deferred",
                        "error": f"{type(exc).__name__}: {exc}",
                        "deferral": {
                            "domain": exc.domain,
                            "cooldown_seconds": exc.cooldown_seconds,
                            "cooldown_source": exc.cooldown_source,
                            "publisher_retry_after_seconds": exc.publisher_retry_after_seconds,
                            "retry_after_header_present": exc.retry_after_header_present,
                        },
                    })
                    raise
                except HTTPStatusError as exc:
                    if exc.status_code == 404:
                        parser.parse([])
                        robots_cache[robots_url] = {"parser": parser, "status": 404}
                    else:
                        robots_audit.append({
                            "url": url, "robots_url": robots_url,
                            "status": exc.status_code, "allowed": None,
                            "outcome": "check_failed",
                            "error": f"{type(exc).__name__}: {exc}",
                        })
                        raise
                except Exception as exc:
                    robots_audit.append({
                        "url": url, "robots_url": robots_url, "status": None,
                        "allowed": None, "outcome": "check_failed",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    raise
            cached = robots_cache[robots_url]
            allowed = bool(cached["parser"].can_fetch(USER_AGENT, url))
            robots_audit.append({"url": url, "robots_url": robots_url,
                                 "status": cached.get("status"), "allowed": allowed,
                                 "outcome": "allowed" if allowed else "denied"})
            return allowed

        search = (BraveSourceSearch(os.environ["BRAVE_SEARCH_API_KEY"])
                  if cfg["mode"] != "exact_url" else None)
        discovery = SourceDiscovery(search, RobotsCheckedTransport(), HTMLScraper(raw_store=raw_dir),
                                    url_allowed=robots_allowed)
        try:
            result = discovery.discover(
                cfg["domain"], keywords=os.environ.get("KEYWORDS") or None,
                search_count=cfg["search_count"], scrape_limit=cfg["scrape_limit"],
                max_depth=cfg["max_depth"],
                seed_urls=[cfg["source_url"]] if cfg["mode"] in {"exact_url", "both"} else [],
                use_brave=cfg["mode"] in {"domain_search", "both"},
            )
            discovery_data = result.to_dict()
            errors = discovery_data.get("errors", [])
            pages = discovery_data.get("scraped_pages", [])
            deferred = bool(errors) and not pages and all(
                "deferred" in str(item).lower() or "robots_policy_denied" in str(item)
                for item in errors
            )
            status = "success" if pages or discovery_data.get("feed_urls") else ("deferred" if deferred else "failed")
            report = {
                "schema_version": 1, "trial": "http-dev-web-scraper",
                "created_at": now.isoformat(),
                "run": {"run_id": run_id, "run_attempt": attempt,
                        "repository": os.environ.get("GITHUB_REPOSITORY"),
                        "commit": os.environ.get("GITHUB_SHA"),
                        "workflow_url": os.environ.get("RUN_URL")},
                "request": {k: v for k, v in cfg.items()},
                "execution": {"manual_only": True, "live_trading": False,
                              "brave_search_calls": discovery_data.get("brave_search_calls", 0),
                              "robots_checks": len(robots_audit),
                              "request_governance_waits": governed_transport.waits,
                              "raw_html_stored": True,
                              "raw_archive": raw_dir.as_posix()},
                "sources": [{
                    "name": cfg["domain"], "source_url": cfg["source_url"],
                    "publisher_domain": cfg["domain"], "mode": cfg["mode"],
                    "status": status, "robots_checks": robots_audit,
                    "discovery": discovery_data,
                }],
                "summary": {
                    "overall_status": status,
                    "discovered_links": len(discovery_data.get("links", [])),
                    "scraped_pages": len(pages),
                    "feed_urls": len(discovery_data.get("feed_urls", [])),
                    "feed_entries": len(discovery_data.get("feed_entries", [])),
                    "brave_search_calls": discovery_data.get("brave_search_calls", 0),
                    "robots_checks": len(robots_audit),
                    "request_governance_wait_count": len(governed_transport.waits),
                    "request_governance_wait_seconds": round(
                        sum(item["seconds"] for item in governed_transport.waits), 2
                    ),
                    "errors": len(errors),
                },
            }
        except Exception as exc:
            report = {
                "schema_version": 1, "trial": "http-dev-web-scraper",
                "created_at": now.isoformat(),
                "run": {"run_id": run_id, "run_attempt": attempt},
                "request": cfg, "execution": {"manual_only": True, "live_trading": False},
                "sources": [], "summary": {"overall_status": "failed", "error": f"{type(exc).__name__}: {exc}"},
            }

    report_path = research_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if report.get("sources"):
        # Keep each run's observations in its own immutable files. Never append
        # to a cross-run ledger that another workflow may be updating.
        appended = append_events(ledger_path, report_events(report, run_id=run_id, run_attempt=attempt))
        search_appended = append_events(
            search_ledger_path, search_result_events(report, run_id=run_id, run_attempt=attempt)
        )
        acquisition_appended = append_events(
            acquisition_ledger_path, acquisition_events(report, run_id=run_id, run_attempt=attempt)
        )
        report["execution"]["observations"] = {
            "discovered_links": {"path": ledger_path.as_posix(), "events_written": appended, "immutable_per_run": True},
            "search_results": {"path": search_ledger_path.as_posix(), "events_written": search_appended, "immutable_per_run": True},
            "acquisition_events": {"path": acquisition_ledger_path.as_posix(), "events_written": acquisition_appended, "immutable_per_run": True},
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Ensure SQLite WAL data is checkpointed before exporting the database file.
    with sqlite3.connect(state_db) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    summary = report.get("summary", {})
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write("## HTTP web-scraper trial\n\n")
            handle.write(f"- Publisher: {cfg['domain']}\n- Mode: {cfg['mode']}\n")
            handle.write(f"- Outcome: {summary.get('overall_status', 'unknown')}\n")
            for key in ("discovered_links", "scraped_pages", "feed_urls", "feed_entries", "brave_search_calls", "robots_checks", "request_governance_wait_count", "request_governance_wait_seconds"):
                if key in summary:
                    handle.write(f"- {key.replace('_', ' ').title()}: {summary[key]}\n")
            handle.write(f"\nPrivate export target: `research/crypto/source-trials/{date_key}/{run_key}/`\n")
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with open(output_file, "a", encoding="utf-8") as handle:
            handle.write(f"report_path={report_path.as_posix()}\n")
            handle.write(f"raw_dir={raw_dir.as_posix()}\n")
    print(json.dumps({"report": report_path.as_posix(), "summary": summary}, ensure_ascii=False))
    return 1 if summary.get("overall_status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
