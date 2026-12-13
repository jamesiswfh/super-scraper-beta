import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from web_scraper_trial import validate_request


class WebScraperTrialValidationTests(unittest.TestCase):
    def valid(self, **overrides):
        values = {
            "source_url": "https://example.com/article",
            "mode": "exact_url",
            "search_count": "5",
            "scrape_limit": "1",
            "max_depth": "0",
            "request_delay": "10",
        }
        values.update(overrides)
        return validate_request(**values)

    def test_accepts_https_seed_and_returns_publisher_boundary(self):
        result = self.valid()
        self.assertEqual(result["domain"], "example.com")
        self.assertEqual(result["source_url"], "https://example.com/article")

    def test_rejects_non_https(self):
        with self.assertRaises(ValueError):
            self.valid(source_url="http://example.com/article")

    def test_rejects_credentials_and_nonstandard_port(self):
        with self.assertRaises(ValueError):
            self.valid(source_url="https://user:pass@example.com/article")
        with self.assertRaises(ValueError):
            self.valid(source_url="https://example.com:8443/article")

    def test_rejects_control_characters(self):
        with self.assertRaises(ValueError):
            self.valid(source_url="https://example.com/a\nforged=value")

    def test_rejects_off_spec_limits(self):
        with self.assertRaises(ValueError):
            self.valid(scrape_limit="4")
        with self.assertRaises(ValueError):
            self.valid(max_depth="2")
        with self.assertRaises(ValueError):
            self.valid(request_delay="1")

    def test_accepts_brave_modes(self):
        self.assertEqual(self.valid(mode="domain_search")["mode"], "domain_search")
        self.assertEqual(self.valid(mode="both")["mode"], "both")


if __name__ == "__main__":
    unittest.main()
