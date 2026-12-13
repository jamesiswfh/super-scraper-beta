import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sssbot import __main__ as cli
from sssbot.queue import stats


class QueueCollectCliTests(unittest.TestCase):
    def test_queue_collect_reports_inserted_and_seen_deduped_items(self):
        item = {
            "source_type": "rss_atom", "feed_name": "Demo",
            "feed_url": "https://example.com/rss", "title": "Headline",
            "url": "https://example.com/post", "published": "2026-12-01",
            "summary": "Summary", "author": None, "tags": [],
            "entry_id": "entry-1", "collected_at": "2026-12-07T00:00:00+00:00",
            "content": None, "content_fetched": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "feeds.json"
            queue_db = str(Path(tmp) / "queue.sqlite")
            state_db = str(Path(tmp) / "state.sqlite")
            config_path.write_text(json.dumps({
                "defaults": {"queue_db": queue_db, "state_db": state_db},
                "feeds": [{"name": "Demo", "url": "https://example.com/rss"}],
            }), encoding="utf-8")

            for expected_inserted in (1, 0):
                stdout = io.StringIO()
                with patch.object(cli.sys, "argv", ["sssbot", "queue-collect", "--config", str(config_path)]), \
                     patch.object(cli, "collect_feed_results", return_value=([item], [
                         {"feed": "Demo", "status": "success", "items": 1}
                     ])), contextlib.redirect_stdout(stdout):
                    self.assertEqual(cli.main(), 0)
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["inserted"], expected_inserted)
                self.assertEqual(result["enqueue_requests"], 1 if expected_inserted else 0)
                self.assertEqual(result["already_present"], 0)
                self.assertEqual(stats(queue_db)["total"], 1)
                if not expected_inserted:
                    self.assertEqual(result["queue_candidates"], 0)

    def test_enqueue_failure_does_not_mark_rss_entries_seen(self):
        items = [
            {"source_type": "rss_atom", "feed_name": "Demo", "feed_url": "https://example.com/rss",
             "title": f"Headline {i}", "url": f"https://example.com/{i}", "published": None,
             "summary": None, "author": None, "tags": [], "entry_id": f"entry-{i}",
             "collected_at": "2026-12-07T00:00:00+00:00", "content": None, "content_fetched": False}
            for i in range(2)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "feeds.json"
            config_path.write_text(json.dumps({"defaults": {
                "queue_db": str(Path(tmp) / "queue.sqlite"),
                "state_db": str(Path(tmp) / "state.sqlite"),
            }, "feeds": []}), encoding="utf-8")
            real_enqueue = cli.enqueue_with_status
            calls = {"count": 0}

            def flaky_enqueue(db, payload):
                calls["count"] += 1
                if calls["count"] == 2:
                    raise OSError("simulated disk error")
                return real_enqueue(db, payload)

            stdout = io.StringIO()
            with patch.object(cli.sys, "argv", ["sssbot", "queue-collect", "--config", str(config_path)]), \
                 patch.object(cli, "collect_feed_results", return_value=(items, [])), \
                 patch.object(cli, "enqueue_with_status", side_effect=flaky_enqueue), \
                 contextlib.redirect_stdout(stdout):
                self.assertEqual(cli.main(), 1)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["inserted"], 1)
            self.assertEqual(len(result["enqueue_failures"]), 1)

            stdout = io.StringIO()
            with patch.object(cli.sys, "argv", ["sssbot", "queue-collect", "--config", str(config_path)]), \
                 patch.object(cli, "collect_feed_results", return_value=(items, [])), \
                 contextlib.redirect_stdout(stdout):
                self.assertEqual(cli.main(), 0)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["inserted"], 1)
            self.assertEqual(result["already_present"], 1)
            self.assertEqual(stats(str(Path(tmp) / "queue.sqlite"))["total"], 2)


if __name__ == "__main__":
    unittest.main()
