import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from sssbot.link_ledger import (
    acquisition_events, append_events, blacklist_snapshot, canonicalise_url, queue_snapshot, report_events, search_result_events,
)


class CanonicalUrlTests(unittest.TestCase):
    def test_removes_fragment_tracking_and_sensitive_query_values(self):
        self.assertEqual(
            canonicalise_url("https://EXAMPLE.com/story/?utm_source=x&id=4&token=secret#part"),
            "https://example.com/story?id=4",
        )

    def test_rejects_unsafe_urls(self):
        for value in ("http://example.com/a", "https://user:pass@example.com/a",
                      "https://example.com:8443/a", "not-a-url"):
            with self.subTest(value=value):
                self.assertIsNone(canonicalise_url(value))


class LedgerTests(unittest.TestCase):
    def test_report_events_capture_brave_results_links_feed_entries_and_status(self):
        report = {
            "created_at": "2026-12-08T23:00:00+00:00",
            "sources": [{
                "name": "Example",
                "discovery": {
                    "source_domain": "example.com",
                    "query": "site:example.com bitcoin research",
                    "search_count_requested": 20,
                    "search_results": [{
                        "result_position": 1, "url": "https://example.com/a",
                        "title": "A", "description": "Snippet",
                        "decision": "accepted", "reason": None,
                    }, {
                        "result_position": 2, "url": "https://other.test/b",
                        "title": "B", "decision": "rejected", "reason": "off_domain",
                    }, {
                        "result_position": 3, "url": "http://example.com/insecure?token=hidden",
                        "title": "Insecure", "decision": "rejected",
                        "reason": "invalid_or_non_https_url",
                    }],
                    "links": [{
                        "url": "https://example.com/a", "title": "A",
                        "description": "Snippet", "discovered_by": "brave_search",
                        "source_domain": "example.com", "depth": 0,
                    }],
                    "feed_entries": [{
                        "url": "https://example.com/b", "title": "B",
                        "published": "2026-12-08", "author": "Desk",
                        "summary": "Feed summary",
                    }],
                    "scraped_pages": ["https://example.com/a"],
                    "errors": [{
                        "url": "https://example.com/c",
                        "error": "HTTP 429 rate limited",
                    }],
                },
            }],
        }
        events = report_events(report, run_id="123", run_attempt=1)
        self.assertEqual(sum(e["event_type"] == "brave_result" for e in events), 3)
        brave = [e for e in events if e["event_type"] == "brave_result"]
        self.assertTrue(all(e["query"] == "site:example.com bitcoin research" for e in brave))
        self.assertTrue(all(e["search_count_requested"] == 20 for e in brave))
        self.assertIn("http://example.com/insecure", [e["url"] for e in brave])
        self.assertEqual(sum(e["event_type"] == "link_discovered" for e in events), 1)
        self.assertEqual(sum(e["event_type"] == "feed_entry_discovered" for e in events), 1)
        self.assertIn("deferred", [e.get("status") for e in events])
        self.assertTrue(all("html" not in e and "body" not in e for e in events))

    def test_dedicated_search_ledger_preserves_accepted_and_rejected_results(self):
        report = {
            "created_at": "2026-12-13T12:00:00+00:00",
            "sources": [{"name": "example.com", "discovery": {
                "source_domain": "example.com", "query": "site:example.com crypto",
                "search_count_requested": 20, "search_results": [
                    {"result_position": 1, "url": "https://example.com/a?utm_source=x",
                     "title": "A", "description": "Snippet", "decision": "accepted"},
                    {"result_position": 2, "url": "https://other.test/b",
                     "title": "B", "decision": "rejected", "reason": "off_domain"},
                ],
            }}],
        }
        events = search_result_events(report, run_id="run-1")
        self.assertEqual(len(events), 2)
        self.assertEqual([e["decision"] for e in events], ["accepted", "rejected"])
        self.assertEqual(events[0]["url"], "https://example.com/a")
        self.assertEqual(events[1]["url"], "https://other.test/b")
        self.assertTrue(all(e["provider"] == "brave_web_search" for e in events))
        self.assertNotIn("utm_source", str(events))

    def test_acquisition_ledger_records_success_failure_block_and_deferral(self):
        report = {
            "created_at": "2026-12-13T12:00:00+00:00",
            "sources": [{"name": "example.com", "discovery": {
                "scraped_pages": ["https://example.com/a"],
                "feed_urls": ["https://example.com/feed.xml"],
                "errors": [
                    {"url": "https://example.com/b", "error": "HTTP 500 server error"},
                    {"url": "https://example.com/c", "error": "robots_policy_denied"},
                    {"url": "https://example.com/d", "error": "AcquisitionDeferred"},
                ],
            }}],
        }
        events = acquisition_events(report, run_id="run-2")
        self.assertEqual([e["status"] for e in events],
                         ["acquired", "acquired", "failed", "blocked", "deferred"])
        self.assertEqual(len({e["event_id"] for e in events}), 5)
        self.assertTrue(all(e["event_type"] == "acquisition_attempt" for e in events))

    def test_append_is_idempotent_and_queue_deduplicates_across_observations(self):
        report = {
            "created_at": "2026-12-08T23:00:00+00:00",
            "sources": [{
                "name": "Example",
                "discovery": {
                    "links": [{
                        "url": "https://example.com/a?utm_source=one",
                        "title": "A", "discovered_by": "brave_search",
                    }, {
                        "url": "https://example.com/a?utm_source=two",
                        "title": "A updated", "discovered_by": "feed",
                    }],
                    "feed_entries": [], "scraped_pages": [], "errors": [],
                },
            }],
        }
        events = report_events(report, run_id="123")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "links.jsonl"
            self.assertEqual(append_events(path, events), 2)
            self.assertEqual(append_events(path, events), 0)
            rows = queue_snapshot(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["url"], "https://example.com/a")
            self.assertEqual(rows[0]["observations"], 2)
            self.assertEqual(rows[0]["discovery_methods"], ["brave_search", "feed"])
            self.assertEqual(rows[0]["status"], "discovered")

    def test_old_feed_entries_are_marked_stale_and_not_pending(self):
        report = {
            "created_at": "2026-12-08T23:00:00+00:00",
            "sources": [{
                "name": "Example",
                "discovery": {
                    "feed_entries": [{
                        "url": "https://example.com/old",
                        "title": "Old article",
                        "published": "2025-01-01T00:00:00Z",
                    }],
                    "links": [], "scraped_pages": [], "errors": [],
                },
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "links.jsonl"
            append_events(path, report_events(report, run_id="old-run"))
            rows = queue_snapshot(path, max_age_days=14)
            self.assertEqual(rows[0]["status"], "stale")

    def test_malformed_ledger_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "links.jsonl"
            path.write_text("{broken\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                append_events(path, [])


    def test_navigation_urls_are_blacklisted_per_domain_until_review_date(self):
        report = {
            "created_at": "2026-12-01T12:00:00+00:00",
            "sources": [{
                "name": "Example",
                "discovery": {
                    "search_results": [
                        {"url": "https://example.com/latest?utm_source=x",
                         "decision": "rejected", "reason": "navigation_candidate"},
                        {"url": "https://example.com/about",
                         "decision": "rejected", "reason": "navigation_candidate"},
                        {"url": "https://example.com/story",
                         "decision": "rejected", "reason": "off_domain"},
                    ],
                    "links": [], "feed_entries": [], "scraped_pages": [], "errors": [],
                },
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "links.jsonl"
            append_events(path, report_events(report, run_id="blacklist"))
            active = blacklist_snapshot(
                path, review_after_days=30,
                now=datetime(2026, 12, 15, tzinfo=timezone.utc),
            )
            self.assertEqual(len(active), 2)
            self.assertTrue(all(item["domain"] == "example.com" for item in active))
            self.assertTrue(all(item["status"] == "active" for item in active))
            due = blacklist_snapshot(
                path, review_after_days=30,
                now=datetime(2027, 1, 5, tzinfo=timezone.utc),
            )
            self.assertTrue(all(item["status"] == "review_due" for item in due))


if __name__ == "__main__":
    unittest.main()
