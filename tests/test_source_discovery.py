import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from sssbot.domain_manager import AcquisitionDeferred
from sssbot.source_discovery import (
    BraveSourceSearch, SourceDiscovery, SourceDiscoveryError,
    SourceSearchQuery, normalise_domain,
)


class QueryTests(unittest.TestCase):
    def test_brave_query_targets_research_and_excludes_navigation(self):
        query = SourceSearchQuery("coindesk.com", " Solana ", count=5).brave_query
        self.assertIn("site:coindesk.com", query)
        self.assertIn("bitcoin OR cryptocurrency OR blockchain OR web3", query)
        self.assertIn("news OR research OR analysis", query)
        self.assertIn("Solana", query)
        self.assertIn("-about", query)
        self.assertIn("-search", query)

    def test_domain_normalisation_and_rejection(self):
        self.assertEqual(normalise_domain(" WWW.Example.COM. "), "www.example.com")
        for value in ("https://example.com", "example.com/path", "localhost", "bad domain"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalise_domain(value)

    def test_count_limit(self):
        with self.assertRaises(ValueError):
            SourceSearchQuery("example.com", count=21)


class BraveTests(unittest.TestCase):
    def test_sends_site_query_and_api_key(self):
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=200, json=lambda: {
            "web": {"results": [{"url": "https://example.com/a"}]}})
        client = BraveSourceSearch("test-key", session=session)
        result = client.search(SourceSearchQuery("example.com"))
        self.assertEqual(len(result), 1)
        args, kwargs = session.get.call_args
        self.assertIn("site:example.com", kwargs["params"]["q"])
        self.assertIn("bitcoin OR cryptocurrency OR blockchain OR web3", kwargs["params"]["q"])
        self.assertIn("-about", kwargs["params"]["q"])
        self.assertEqual(kwargs["headers"]["X-Subscription-Token"], "test-key")
        self.assertFalse(kwargs["allow_redirects"])

    def test_preserves_complete_brave_response_payload(self):
        payload = {
            "web": {"results": [{"url": "https://example.com/a", "title": "A"}],
                    "total": 1, "some_provider_metadata": {"flag": True}},
            "query": {"original": "site:example.com"},
        }
        session = Mock()
        session.get.return_value = SimpleNamespace(
            status_code=200, headers={"x-provider-request-id": "request-1"},
            json=lambda: payload,
        )
        client = BraveSourceSearch("test-key", session=session)
        client.search(SourceSearchQuery("example.com"))
        self.assertEqual(client.last_response["payload"], payload)
        self.assertEqual(client.last_response["http_status"], 200)
        self.assertEqual(client.last_response["response_headers"]["x-provider-request-id"], "request-1")
        self.assertNotIn("test-key", str(client.last_response))

    def test_rate_limit_is_not_bypassed(self):
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=429)
        with self.assertRaises(SourceDiscoveryError):
            BraveSourceSearch("test-key", session=session).search(SourceSearchQuery("example.com"))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.search = Mock()
        self.transport = Mock()
        self.scraper = Mock()
        self.search.search.return_value = [
            {"url": "https://example.com/a", "title": "A"},
            {"url": "https://sub.example.com/b", "title": "B"},
            {"url": "https://example.com/about", "title": "About"},
            {"url": "https://example.com/category/markets", "title": "Markets"},
            {"url": "https://attacker.test/evil", "title": "Evil"},
            {"url": "http://example.com/insecure", "title": "HTTP"},
            {"url": "https://example.com/a#fragment", "title": "Duplicate"},
        ]

    def test_seed_filter_and_same_domain_expansion(self):
        self.transport.get.side_effect = [
            SimpleNamespace(url="https://example.com/a"),
            SimpleNamespace(url="https://sub.example.com/b"),
        ]
        self.scraper.scrape.side_effect = [
            SimpleNamespace(links=[
                {"url": "https://example.com/c", "text": "C"},
                {"url": "https://external.test/x", "text": "External"},
                {"url": "https://attacker.test.evil/example", "text": "Tricky"},
            ]),
            SimpleNamespace(links=[]),
        ]
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover(
            "example.com", scrape_limit=2, max_depth=1)
        urls = [x.url for x in report.links]
        self.assertEqual(urls, ["https://example.com/a", "https://sub.example.com/b",
                                "https://example.com/c"])
        self.assertEqual(len(report.external_links), 2)
        self.assertEqual(report.links[-1].discovered_by, "page_scrape")
        self.assertEqual(report.links[-1].parent_url, "https://example.com/a")
        self.assertEqual(self.transport.get.call_count, 2)

    def test_full_scraped_document_is_retained_in_report(self):
        self.transport.get.return_value = SimpleNamespace(url="https://example.com/a")
        document = {
            "document_id": "doc-1", "content": "Complete extracted article text",
            "title": "Research article", "headings": [{"level": "1", "text": "Research"}],
            "links": [], "structured_data": {"json-ld": [{"@type": "Article"}]},
            "raw_html_ref": "research/crypto/archive/raw/aa/body.html.gz",
        }
        self.scraper.scrape.return_value = SimpleNamespace(
            is_feed=False, links=[], to_dict=lambda: document,
        )
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover(
            "example.com", scrape_limit=1, max_depth=0,
        )
        self.assertEqual(report.to_dict()["documents"], [document])

    def test_scrape_limit_and_depth_zero(self):
        self.transport.get.return_value = SimpleNamespace(url="https://example.com/a")
        self.scraper.scrape.return_value = SimpleNamespace(links=[
            {"url": "https://example.com/c", "text": "C"}])
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover(
            "example.com", scrape_limit=1, max_depth=0)
        self.assertEqual(len(report.scraped_pages), 1)
        self.assertEqual(len(report.links), 2)
        self.assertEqual(self.transport.get.call_count, 1)

    def test_acquisition_deferred_preserves_structured_cooldown_diagnostics(self):
        self.transport.get.side_effect = AcquisitionDeferred(
            "HTTP 429 rate limited by example.com; publisher Retry-After is 120 seconds",
            domain="example.com", cooldown_seconds=120,
            cooldown_source="publisher_retry_after",
            publisher_retry_after_seconds=120,
            retry_after_header_present=True,
        )
        report = SourceDiscovery(None, self.transport, self.scraper).discover(
            "example.com", seed_urls=["https://example.com/feed.xml"],
            use_brave=False, scrape_limit=1, max_depth=0,
        )
        error = report.errors[0]
        self.assertEqual(error["deferral"]["domain"], "example.com")
        self.assertEqual(error["deferral"]["cooldown_seconds"], 120)
        self.assertEqual(error["deferral"]["cooldown_source"], "publisher_retry_after")
        self.assertEqual(error["deferral"]["publisher_retry_after_seconds"], 120)
        self.assertTrue(error["deferral"]["retry_after_header_present"])

    def test_search_failure_is_reported(self):
        self.search.search.side_effect = RuntimeError("offline")
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover("example.com")
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(report.links, [])

    def test_failed_extraction_records_raw_response_reference(self):
        self.transport.get.return_value = SimpleNamespace(url="https://example.com/a")
        self.scraper.scrape.side_effect = ValueError("invalid article markup")
        self.scraper.last_raw_ref = "research/crypto/archive/raw/aa/body.html.gz"
        self.scraper.last_raw_sha256 = "abc123"
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover(
            "example.com", seed_urls=["https://example.com/a"],
            use_brave=False, scrape_limit=1, max_depth=0,
        )
        self.assertEqual(
            report.errors[0]["raw_response_ref"],
            "research/crypto/archive/raw/aa/body.html.gz",
        )
        self.assertEqual(report.errors[0]["raw_response_sha256"], "abc123")

    def test_page_failure_does_not_abort_other_seeds(self):
        self.transport.get.side_effect = [RuntimeError("blocked"), SimpleNamespace(url="https://sub.example.com/b")]
        self.scraper.scrape.return_value = SimpleNamespace(links=[])
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover(
            "example.com", scrape_limit=2, max_depth=0)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(len(report.scraped_pages), 1)

    def test_exact_manual_url_skips_brave_and_is_scraped(self):
        self.transport.get.return_value = SimpleNamespace(url="https://example.com/news/item")
        self.scraper.scrape.return_value = SimpleNamespace(links=[])
        report = SourceDiscovery(None, self.transport, self.scraper).discover(
            "example.com", seed_urls=["https://example.com/news/item#top"],
            use_brave=False, scrape_limit=1, max_depth=0)
        self.search.search.assert_not_called()
        self.assertEqual(report.links[0].discovered_by, "manual_url")
        self.assertEqual(report.scraped_pages, ["https://example.com/news/item"])

    def test_both_mode_combines_manual_url_and_single_brave_call(self):
        self.transport.get.side_effect = [
            SimpleNamespace(url="https://example.com/manual"),
            SimpleNamespace(url="https://example.com/search-result"),
        ]
        self.scraper.scrape.return_value = SimpleNamespace(links=[])
        report = SourceDiscovery(self.search, self.transport, self.scraper).discover(
            "example.com", seed_urls=["https://example.com/manual"],
            use_brave=True, search_count=10, scrape_limit=2, max_depth=0)
        self.search.search.assert_called_once()
        self.assertEqual([item.discovered_by for item in report.links],
                         ["manual_url", "brave_search", "brave_search"])
        self.assertEqual(self.transport.get.call_count, 2)
        self.assertEqual(report.to_dict()["search_count_requested"], 10)
        self.assertEqual(report.to_dict()["search_results_returned"], 7)
        self.assertEqual(report.to_dict()["brave_search_calls"], 1)

    def test_rss_seed_expands_to_one_article_at_zero_depth_and_reports_entries(self):
        feed_url = "https://example.com/feed.xml"
        article_url = "https://example.com/research/article"
        self.transport.get.side_effect = [
            SimpleNamespace(url=feed_url),
            SimpleNamespace(url=article_url),
        ]
        feed = SimpleNamespace(is_feed=True, entries=[{
            "url": article_url, "title": "Research article",
            "published": "Tue, 08 Dec 2026 10:00:00 GMT",
            "author": "Research Desk", "summary": "Entry summary",
        }], links=[{
            "url": article_url, "title": "Research article",
            "description": "Entry summary",
        }])
        article = SimpleNamespace(is_feed=False, links=[])
        self.scraper.scrape.side_effect = [feed, article]
        report = SourceDiscovery(None, self.transport, self.scraper).discover(
            "example.com", seed_urls=[feed_url], use_brave=False,
            scrape_limit=1, max_depth=0)
        self.assertEqual(report.feed_urls, [feed_url])
        self.assertEqual(report.feed_entries[0]["title"], "Research article")
        self.assertEqual(report.to_dict()["feed_entry_count"], 1)
        self.assertEqual(report.scraped_pages, [article_url])
        self.assertEqual(self.transport.get.call_count, 2)
        self.assertEqual(report.links[1].title, "Research article")
        self.assertEqual(report.links[1].description, "Entry summary")
    def test_ledger_queue_is_prioritised_and_keeps_provenance(self):
        self.transport.get.return_value = SimpleNamespace(url="https://example.com/queued")
        self.scraper.scrape.return_value = SimpleNamespace(links=[])
        report = SourceDiscovery(None, self.transport, self.scraper).discover(
            "example.com", queued_links=[{
                "url": "https://example.com/queued", "title": "Queued article",
                "description": "Previously discovered",
            }], use_brave=False, scrape_limit=1, max_depth=0)
        self.search.search.assert_not_called()
        self.assertEqual(report.links[0].discovered_by, "ledger_queue")
        self.assertEqual(report.links[0].title, "Queued article")
        self.assertEqual(report.scraped_pages, ["https://example.com/queued"])

    def test_robots_gate_prevents_page_fetch(self):
        allowed = Mock(return_value=False)
        report = SourceDiscovery(self.search, self.transport, self.scraper,
                                 url_allowed=allowed).discover(
            "example.com", seed_urls=["https://example.com/manual"],
            use_brave=False, scrape_limit=1, max_depth=0)
        allowed.assert_called_once_with("https://example.com/manual")
        self.transport.get.assert_not_called()
        self.assertEqual(report.errors[0]["error"], "robots_policy_denied")

    def test_robots_check_deferral_is_not_misreported_as_policy_denial(self):
        deferred = AcquisitionDeferred(
            "example.com: hourly request budget exhausted",
            domain="example.com",
        )
        allowed = Mock(side_effect=deferred)
        report = SourceDiscovery(self.search, self.transport, self.scraper,
                                 url_allowed=allowed).discover(
            "example.com", seed_urls=["https://example.com/manual"],
            use_brave=False, scrape_limit=1, max_depth=0)
        allowed.assert_called_once_with("https://example.com/manual")
        self.transport.get.assert_not_called()
        self.assertNotEqual(report.errors[0]["error"], "robots_policy_denied")
        self.assertIn("AcquisitionDeferred", report.errors[0]["error"])
        self.assertEqual(report.errors[0]["deferral"]["domain"], "example.com")
        self.assertIsNone(report.errors[0]["deferral"]["cooldown_seconds"])


if __name__ == "__main__":
    unittest.main()
