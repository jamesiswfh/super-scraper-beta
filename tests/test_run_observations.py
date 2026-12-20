from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sssbot.link_ledger import (
    acquisition_events,
    append_events,
    report_events,
    search_result_events,
)
from sssbot.run_observations import rss_observation, write_rss_observations


class RSSRunObservationTests(unittest.TestCase):
    def test_writer_emits_one_valid_event_per_fetched_item(self):
        items = [
            {
                "url": "https://Example.com/story/1",
                "title": "First",
                "feed_name": "Example feed",
                "configured_feed_url": "https://example.com/feed.xml",
                "entry_id": "entry-1",
                "published": "2026-12-20T09:00:00Z",
                "summary": "Summary one",
            },
            {
                "url": "https://example.com/story/2",
                "title": "Second",
                "feed_name": "Example feed",
                "feed_url": "https://example.com/feed.xml",
                "entry_id": "entry-2",
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "2026-12-20" / "run-123-attempt-1" / "observations.jsonl"
            count = write_rss_observations(
                path, items, run_id="123", run_attempt=1,
                observed_at="2026-12-20T10:00:00+00:00",
            )
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

        self.assertEqual(count, 2)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["event_type"] for row in rows],
                         ["feed_entry_discovered", "feed_entry_discovered"])
        self.assertEqual([row["entry_id"] for row in rows], ["entry-1", "entry-2"])
        self.assertEqual([row["publisher"] for row in rows], ["example.com", "example.com"])
        self.assertEqual([row["run_id"] for row in rows], ["123", "123"])
        self.assertEqual([row["run_attempt"] for row in rows], [1, 1])
        self.assertEqual(len({row["event_id"] for row in rows}), 2)
        self.assertTrue(all(row["schema_version"] == 1 for row in rows))

    def test_event_id_is_stable_for_same_run_position_and_changes_between_attempts(self):
        item = {"url": "https://example.com/a", "entry_id": "entry-a"}
        first = rss_observation(
            item, run_id="123", run_attempt=1, position=1,
            observed_at="2026-12-20T10:00:00Z",
        )
        repeated = rss_observation(
            item, run_id="123", run_attempt=1, position=1,
            observed_at="2026-12-20T11:00:00Z",
        )
        retry = rss_observation(
            item, run_id="123", run_attempt=2, position=1,
            observed_at="2026-12-20T11:00:00Z",
        )
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertNotEqual(first["event_id"], retry["event_id"])

    def test_writer_refuses_to_overwrite_existing_run_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.jsonl"
            write_rss_observations(
                path, [{"url": "https://example.com/a"}],
                run_id="123", run_attempt=1, observed_at="2026-12-20T10:00:00Z",
            )
            original = path.read_text(encoding="utf-8")
            with self.assertRaises(FileExistsError):
                write_rss_observations(
                    path, [{"url": "https://example.com/b"}],
                    run_id="123", run_attempt=1, observed_at="2026-12-20T11:00:00Z",
                )
            self.assertEqual(path.read_text(encoding="utf-8"), original)


class HTTPRunObservationTests(unittest.TestCase):
    def test_http_event_files_are_valid_and_separate_per_run(self):
        report = {
            "created_at": "2026-12-20T10:00:00+00:00",
            "sources": [{
                "name": "example.com",
                "discovery": {
                    "source_domain": "example.com",
                    "query": "site:example.com research",
                    "search_count_requested": 1,
                    "search_results": [{
                        "result_position": 1, "url": "https://example.com/story",
                        "title": "Story", "decision": "accepted",
                    }],
                    "links": [{
                        "url": "https://example.com/story",
                        "title": "Story", "discovered_by": "brave_search",
                    }],
                    "scraped_pages": ["https://example.com/story"],
                    "feed_urls": ["https://example.com/feed.xml"],
                    "feed_entries": [],
                    "errors": [{
                        "url": "https://example.com/limited",
                        "error": "HTTP 429 rate limited",
                    }],
                },
            }],
        }
        run_root = Path("2026-12-20") / "run-456-attempt-1"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_one = root / run_root
            run_two = root / "2026-12-20" / "run-789-attempt-1"
            run_one.mkdir(parents=True)
            run_two.mkdir(parents=True)

            files = {
                "discovered-links.jsonl": report_events(report, run_id="456", run_attempt=1),
                "search-results.jsonl": search_result_events(report, run_id="456", run_attempt=1),
                "acquisition-events.jsonl": acquisition_events(report, run_id="456", run_attempt=1),
            }
            self.assertTrue(all(events for events in files.values()))
            for filename, events in files.items():
                self.assertEqual(append_events(run_one / filename, events), len(events))
                rows = [json.loads(line) for line in (run_one / filename).read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rows), len(events))
                self.assertTrue(all(row["run_id"] == "456" for row in rows))
                self.assertTrue(all(row.get("event_id") for row in rows))

            # A second run writes to a different directory and cannot append to run one.
            second_events = report_events(report, run_id="789", run_attempt=1)
            append_events(run_two / "discovered-links.jsonl", second_events)
            self.assertFalse((run_two / "search-results.jsonl").exists())
            first_rows = [json.loads(line) for line in
                          (run_one / "discovered-links.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(all(row["run_id"] == "456" for row in first_rows))


if __name__ == "__main__":
    unittest.main()
