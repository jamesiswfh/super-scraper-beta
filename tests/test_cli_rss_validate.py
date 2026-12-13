import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sssbot import __main__ as cli


class RSSValidateCommandTests(unittest.TestCase):
    def test_validates_disabled_candidates_without_changing_catalogue(self):
        config = {
            "defaults": {},
            "feeds": [
                {"name": "Candidate A", "url": "https://a.example/rss", "enabled": False},
                {"name": "Candidate B", "url": "https://b.example/rss", "enabled": False},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feeds.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            outcomes = [
                {"feed": "Candidate A", "status": "success", "items": 3},
                {"feed": "Candidate B", "status": "deferred", "items": 0},
            ]
            with patch("sys.argv", ["sssbot", "rss-validate", "--config", str(path), "--limit", "2"]):
                with patch.object(cli, "collect_feed_results", return_value=([{"title": "A"}], outcomes)) as collect:
                    with patch("sys.stdout"):
                        self.assertEqual(cli.main(), 0)
            passed = collect.call_args.args[0]
            self.assertTrue(all(feed["enabled"] for feed in passed["feeds"]))
            self.assertFalse(any(feed["enabled"] for feed in config["feeds"]))


    def test_offset_selects_later_catalogue_batch(self):
        config = {"defaults": {}, "feeds": [
            {"name": "A", "url": "https://a.example/rss", "enabled": False},
            {"name": "B", "url": "https://b.example/rss", "enabled": False},
            {"name": "C", "url": "https://c.example/rss", "enabled": False},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feeds.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with patch("sys.argv", ["sssbot", "rss-validate", "--config", str(path), "--limit", "1", "--offset", "2"]):
                with patch.object(cli, "collect_feed_results", return_value=([{"title": "C"}], [{"feed": "C", "status": "success", "items": 1}])) as collect:
                    with patch("sys.stdout"):
                        self.assertEqual(cli.main(), 0)
            self.assertEqual([x["name"] for x in collect.call_args.args[0]["feeds"]], ["C"])

    def test_rejects_negative_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feeds.json"
            path.write_text(json.dumps({"defaults": {}, "feeds": []}), encoding="utf-8")
            with patch("sys.argv", ["sssbot", "rss-validate", "--config", str(path), "--offset", "-1"]):
                with patch("sys.stderr"):
                    self.assertEqual(cli.main(), 2)

    def test_rejects_zero_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feeds.json"
            path.write_text(json.dumps({"defaults": {}, "feeds": []}), encoding="utf-8")
            with patch("sys.argv", ["sssbot", "rss-validate", "--config", str(path), "--limit", "0"]):
                with patch("sys.stderr"):
                    self.assertEqual(cli.main(), 2)


if __name__ == "__main__":
    unittest.main()
