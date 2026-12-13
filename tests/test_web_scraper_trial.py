import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from sssbot.domain_manager import AcquisitionDeferred
from web_scraper_trial import RequestGovernanceTransport, validate_request


class RequestGovernanceTransportTests(unittest.TestCase):
    def test_waits_once_for_local_minimum_interval_and_retries(self):
        transport = mock.Mock()
        transport.get.side_effect = [
            AcquisitionDeferred(
                "example.com: minimum request interval; retry in 2 seconds",
                domain="example.com", cooldown_seconds=2,
                cooldown_source="minimum_request_interval",
            ),
            "response",
        ]
        sleeper = mock.Mock()
        governed = RequestGovernanceTransport(transport, sleeper=sleeper)
        self.assertEqual(governed.get("https://example.com/robots.txt"), "response")
        sleeper.assert_called_once_with(2.25)
        self.assertEqual(len(governed.waits), 1)
        self.assertEqual(transport.get.call_count, 2)

    def test_does_not_wait_or_retry_publisher_cooldown(self):
        transport = mock.Mock()
        transport.get.side_effect = AcquisitionDeferred(
            "HTTP 429 rate limited by example.com",
            domain="example.com", cooldown_seconds=120,
            cooldown_source="publisher_retry_after",
        )
        sleeper = mock.Mock()
        governed = RequestGovernanceTransport(transport, sleeper=sleeper)
        with self.assertRaises(AcquisitionDeferred):
            governed.get("https://example.com/article")
        sleeper.assert_not_called()
        self.assertEqual(transport.get.call_count, 1)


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

    def test_adds_https_when_scheme_is_omitted(self):
        result = self.valid(source_url="  blog.kraken.com/crypto-education/article  ")
        self.assertEqual(result["domain"], "blog.kraken.com")
        self.assertEqual(
            result["source_url"],
            "https://blog.kraken.com/crypto-education/article",
        )

    def test_adds_https_to_bare_hostname(self):
        result = self.valid(source_url="kraken.com")
        self.assertEqual(result["source_url"], "https://kraken.com")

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
