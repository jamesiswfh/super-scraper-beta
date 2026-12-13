import gzip
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from sssbot.html_scraper import HTMLScraper


HTML = b"""<!doctype html><html lang="en"><head>
<title>Example Research</title><meta name="description" content="A useful description">
<meta property="og:title" content="OG Research">
<meta name="author" content="Research Desk">
<link rel="canonical" href="https://example.com/canonical">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Article","headline":"Example Research"}</script>
</head><body><nav>Navigation noise</nav><main><h1>Research headline</h1>
<p>This is the substantive article content for extraction.</p><a href="/related">Related research</a>
<a href="https://other.example/page">External page</a></main><footer>Footer noise</footer></body></html>"""


def result(body=HTML, url="https://example.com/article", headers=None):
    return SimpleNamespace(requested_url=url, url=url, status_code=200,
                           headers=headers or {"content-type": "text/html; charset=utf-8"},
                           body=body, text=body.decode("utf-8", errors="replace"))


class HTMLScraperTests(unittest.TestCase):
    def test_extracts_metadata_content_links_and_structured_data(self):
        doc = HTMLScraper().scrape(result())
        self.assertEqual(doc.title, "OG Research")
        self.assertEqual(doc.description, "A useful description")
        self.assertEqual(doc.author, "Research Desk")
        self.assertEqual(doc.canonical_url, "https://example.com/canonical")
        self.assertIn("substantive article content", doc.content)
        self.assertNotIn("Navigation noise", doc.content)
        self.assertEqual(len(doc.headings), 1)
        self.assertEqual(doc.links[0]["url"], "https://example.com/related")
        self.assertEqual(doc.links[0]["scope"], "internal")
        self.assertIn("json-ld", doc.structured_data)
        self.assertEqual(doc.response_headers["content-type"], "text/html; charset=utf-8")

    def test_preserves_raw_html_content_addressed(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = HTMLScraper(raw_store=tmp).scrape(result())
            path = Path(doc.raw_html_ref)
            self.assertTrue(path.exists())
            self.assertEqual(gzip.decompress(path.read_bytes()), HTML)
            self.assertEqual(doc.raw_html_sha256, hashlib.sha256(HTML).hexdigest())
            self.assertTrue(path.name.endswith(".html.gz"))

    def test_empty_html_rejected(self):
        with self.assertRaises(ValueError):
            HTMLScraper().scrape(result(body=b"  "))

    def test_rss_feed_extracts_article_entries(self):
        body = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>CoinDesk</title>
        <description>Crypto news</description>
        <item><title>Bitcoin market update</title>
        <link>https://www.coindesk.com/markets/bitcoin-update</link>
        <description>Market summary</description></item>
        </channel></rss>"""
        doc = HTMLScraper().scrape(result(
            body=body, headers={"content-type": "application/rss+xml; charset=utf-8"}))
        self.assertTrue(doc.is_feed)
        self.assertEqual(doc.title, "CoinDesk")
        self.assertEqual(len(doc.links), 1)
        self.assertEqual(doc.links[0]["title"], "Bitcoin market update")
        self.assertEqual(doc.links[0]["url"], "https://www.coindesk.com/markets/bitcoin-update")

    def test_feed_is_detected_when_publisher_uses_generic_html_content_type(self):
        body = b"""<?xml version='1.0'?><rss version='2.0'><channel><title>Generic feed</title>
        <item><title>Latest research</title><link>https://example.com/latest-research</link>
        <pubDate>Tue, 08 Dec 2026 10:00:00 GMT</pubDate><author>Research Desk</author>
        <description>Feed summary</description></item></channel></rss>"""
        doc = HTMLScraper().scrape(result(body=body, headers={"content-type": "text/html"}))
        self.assertTrue(doc.is_feed)
        self.assertEqual(len(doc.entries), 1)
        self.assertEqual(doc.entries[0]["title"], "Latest research")
        self.assertEqual(doc.entries[0]["author"], "Research Desk")
        self.assertEqual(doc.entries[0]["summary"], "Feed summary")

    def test_atom_feed_extracts_alternate_entry_links(self):
        body = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom"><title>Research feed</title>
        <entry><title>DeFi update</title>
        <link rel="alternate" href="https://example.com/defi-update"/>
        <summary>Protocol research</summary></entry></feed>"""
        doc = HTMLScraper().scrape(result(
            body=body, headers={"content-type": "application/atom+xml"}))
        self.assertTrue(doc.is_feed)
        self.assertEqual(doc.links[0]["title"], "DeFi update")
        self.assertIn("Protocol research", doc.content)

    def test_preserves_raw_feed_xml_content_addressed(self):
        body = b"<?xml version='1.0'?><rss version='2.0'><channel><title>Archive feed</title></channel></rss>"
        with tempfile.TemporaryDirectory() as tmp:
            doc = HTMLScraper(raw_store=tmp).scrape(result(
                body=body, headers={"content-type": "application/rss+xml"}))
            path = Path(doc.raw_html_ref)
            self.assertTrue(path.exists())
            self.assertEqual(gzip.decompress(path.read_bytes()), body)
            self.assertTrue(path.name.endswith(".xml.gz"))
            self.assertEqual(doc.raw_html_sha256, hashlib.sha256(body).hexdigest())

    def test_preserves_response_body_before_extraction_failure(self):
        body = b""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                HTMLScraper(raw_store=tmp).scrape(result(body=body))
            files = list(Path(tmp).rglob("*.html.gz"))
            self.assertEqual(len(files), 1)
            self.assertEqual(gzip.decompress(files[0].read_bytes()), body)

    def test_unrecognised_xml_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "not a recognised RSS or Atom feed"):
            HTMLScraper().scrape(result(
                body=b"<root><item>not a feed</item></root>",
                headers={"content-type": "application/xml"}))
    def test_non_html_rejected(self):
        with self.assertRaises(ValueError):
            HTMLScraper().scrape(result(headers={"content-type": "application/pdf"}))

    def test_oversized_html_rejected(self):
        with self.assertRaises(ValueError):
            HTMLScraper(max_html_bytes=10).scrape(result())

    def test_links_are_deduplicated_and_unsafe_schemes_ignored(self):
        body = b'<html><body><a href="javascript:alert(1)">bad</a><a href="/x">one</a><a href="/x">two</a></body></html>'
        doc = HTMLScraper().scrape(result(body=body))
        self.assertEqual(len(doc.links), 1)

    def test_jsonld_fills_missing_article_metadata(self):
        body = b'<html><head><script type="application/ld+json">{"@type":"NewsArticle","headline":"JSON title","description":"JSON description","author":{"name":"A. Writer"},"datePublished":"2026-12-01"}</script></head><body><article><p>Article text long enough to extract.</p></article></body></html>'
        doc = HTMLScraper().scrape(result(body=body))
        self.assertEqual(doc.title, "JSON title")
        self.assertEqual(doc.description, "JSON description")
        self.assertEqual(doc.author, "A. Writer")
        self.assertEqual(doc.published_at, "2026-12-01")

    def test_charset_is_respected_by_http_result_text(self):
        from sssbot.http_engine import HTTPResult
        body = "<html><body><article><p>Café research article content.</p></article></body></html>".encode("iso-8859-1")
        response = HTTPResult("https://example.com/a", "https://example.com/a", 200,
                              {"content-type": "text/html; charset=iso-8859-1"}, body)
        doc = HTMLScraper().scrape(response)
        self.assertIn("Café", doc.content)

    def test_observation_envelope(self):
        observation = HTMLScraper().scrape(result()).to_observation()
        self.assertEqual(observation["observation_type"], "web_document")
        self.assertEqual(observation["fingerprint"], observation["record"]["content_sha256"])


if __name__ == "__main__":
    unittest.main()
