import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from sssbot.rss import FeedSafetyError, _validate_url, _dedupe_with_state, stable_entry_id, collect_feed, collect_feed_results, _get_bytes, parse_feed_payload
from sssbot.domain_manager import AcquisitionDeferred
from sssbot.observation import to_observation


class SafetyTests(unittest.TestCase):
    def test_localhost_rejected(self):
        with self.assertRaises(FeedSafetyError):
            _validate_url("https://localhost/feed.xml")

    def test_private_literal_ip_rejected(self):
        with self.assertRaises(FeedSafetyError):
            _validate_url("http://127.0.0.1/feed.xml", require_https=False)

    def test_embedded_credentials_rejected(self):
        with self.assertRaises(FeedSafetyError):
            _validate_url("https://user:pass@example.com/feed.xml")

    def test_http_blocked_by_default(self):
        with self.assertRaises(FeedSafetyError):
            _validate_url("http://example.com/feed.xml")

    def test_public_dns_validation(self):
        records = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("sssbot.rss.socket.getaddrinfo", return_value=records):
            self.assertEqual(_validate_url("https://example.com/feed"), "https://example.com/feed")

    def test_mixed_public_private_dns_rejected(self):
        records = [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("10.0.0.2", 443))]
        with patch("sssbot.rss.socket.getaddrinfo", return_value=records):
            with self.assertRaises(FeedSafetyError):
                _validate_url("https://example.com/feed")

    def test_stable_id(self):
        item = {"id": "urn:test:1", "title": "Test"}
        self.assertEqual(stable_entry_id(item, "https://feed.example/rss"), stable_entry_id(item, "https://feed.example/rss"))

    def test_state_deduplicates_across_runs(self):
        item = {"entry_id": "abc123", "feed_name": "Test"}
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.sqlite")
            self.assertEqual(_dedupe_with_state([item], state), [item])
            self.assertEqual(_dedupe_with_state([item], state), [])

    def test_observation_adapter(self):
        raw = {"source_type":"rss_atom", "feed_name":"Demo", "feed_url":"https://demo/feed",
               "title":"Headline", "url":"https://demo/post", "published":"2026-01-01",
               "summary":"Summary", "author":"A", "tags":["demo"], "entry_id":"abc",
               "collected_at":"2026-01-02", "content":None, "content_fetched":False}
        result = to_observation(raw)
        self.assertEqual(result["observation_type"], "web_feed_entry")
        self.assertEqual(result["fingerprint"], "abc")
        self.assertEqual(result["source"]["name"], "Demo")

    def test_full_article_body_is_extracted_from_rss_content(self):
        rss = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel><title>Test Channel</title>
        <item><title>Full story</title><link>https://public.example/article</link>
        <content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">
          <![CDATA[<article><p>First paragraph.</p><p>Second paragraph.</p></article>]]>
        </content:encoded>
        <description>Short summary.</description></item>
        </channel></rss>"""
        with patch("sssbot.rss._get_bytes", return_value=(rss, "https://public.example/rss")):
            records = collect_feed({"name": "Test", "url": "https://public.example/rss"}, {})
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["article_body"], "First paragraph. Second paragraph.")
        self.assertEqual(records[0]["body_source"], "rss_content")
        self.assertEqual(records[0]["body_status"], "available")

    def test_rss_entries_are_ordered_by_publication_date(self):
        parsed = MagicMock()
        parsed.bozo = False
        parsed.feed = {"title": "Test"}
        parsed.entries = [
            {"title": "Older", "link": "https://public.example/old",
             "published": "Mon, 01 Dec 2025 10:00:00 GMT",
             "published_parsed": time.strptime("Mon, 01 Dec 2025 10:00:00 GMT", "%a, %d %b %Y %H:%M:%S %Z")},
            {"title": "Newest", "link": "https://public.example/new",
             "published": "Tue, 02 Dec 2025 10:00:00 GMT",
             "published_parsed": time.strptime("Tue, 02 Dec 2025 10:00:00 GMT", "%a, %d %b %Y %H:%M:%S %Z")},
        ]
        with patch("sssbot.rss._get_bytes", return_value=(b"<rss/>", "https://public.example/rss")), patch("sssbot.rss.feedparser.parse", return_value=parsed):
            records = collect_feed({"name": "Test", "url": "https://public.example/rss"},
                                   {"max_entries_per_feed": 1})
        self.assertEqual([item["title"] for item in records], ["Newest"])

    def test_malformed_rss_xml_uses_local_recovery(self):
        malformed = b"<?xml version='1.0'?><rss version='2.0'><channel><title>Recovered</title><item><title>Story</title><link>https://public.example/story</link></item></channel></rss><broken>"
        parsed = parse_feed_payload(malformed)
        self.assertTrue(parsed.entries)
        self.assertEqual(parsed.feed.get("title"), "Recovered")

    def test_mismatched_markup_inside_rss_item_recovers_entries(self):
        malformed = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel><title>Santiment-like feed</title>
        <item><title>Recovered story</title>
        <link>https://public.example/story</link>
        <description><p>Text with <strong>broken markup</p></description>
        </item></channel></rss>"""
        parsed = parse_feed_payload(malformed)
        self.assertTrue(parsed.entries)
        self.assertEqual(parsed.feed.get("title"), "Santiment-like feed")
        self.assertEqual(parsed.entries[0].get("title"), "Recovered story")

    def test_malformed_item_markup_preserves_multiple_sibling_entries(self):
        # Synthetic publisher-style RSS fixture: a mismatched inline tag in
        # the first description must not discard the later well-formed item.
        malformed = b"""<?xml version='1.0'?>
        <rss version="2.0"><channel><title>Publisher feed fixture</title>
        <item><title>First recovered story</title>
        <link>https://public.example/first-story</link>
        <description><p>Text with <strong>broken inline markup</p></description>
        </item>
        <item><title>Second recovered story</title>
        <link>https://public.example/second-story</link>
        <description>Valid sibling item</description></item>
        </channel></rss>"""
        parsed = parse_feed_payload(malformed)
        self.assertEqual(parsed.feed.get("title"), "Publisher feed fixture")
        self.assertEqual(
            [entry.get("title") for entry in parsed.entries],
            ["First recovered story", "Second recovered story"],
        )
        self.assertEqual(
            [entry.get("link") for entry in parsed.entries],
            ["https://public.example/first-story", "https://public.example/second-story"],
        )

    def test_recovery_does_not_accept_non_feed_html(self):
        parsed = parse_feed_payload(b"<html><body><p>Not an RSS feed</p></body></html>")
        self.assertFalse(parsed.entries)

    def test_rss_parse_and_entry_metadata(self):
        rss = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel><title>Test Channel</title>
        <item><title>New item</title><link>https://public.example/article</link>
        <guid>urn:item:1</guid><pubDate>Mon, 01 Dec 2025 10:00:00 GMT</pubDate>
        <description>Article summary</description><author>Author</author></item>
        </channel></rss>"""
        with patch("sssbot.rss._get_bytes", return_value=(rss, "https://public.example/rss")):
            records = collect_feed({"name":"Test","url":"https://public.example/rss","enabled":True,"tags":["test"]},{})
        self.assertEqual(len(records), 1)
        item = records[0]
        self.assertEqual(item["title"], "New item")
        self.assertEqual(item["feed_title"], "Test Channel")
        self.assertEqual(item["summary"], "Article summary")
        self.assertEqual(item["published"], "Mon, 01 Dec 2025 10:00:00 GMT")
        self.assertEqual(item["author"], "Author")
        self.assertTrue(item["entry_id"])


    def test_rss_captures_extended_metadata_and_raw_entry(self):
        rss = b"""<?xml version="1.0"?>
        <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>
        <title>Metadata Feed</title><description>Feed description</description><language>en-gb</language>
        <item><title>Metadata story</title><link>https://publisher.example/story</link>
        <guid isPermaLink="false">urn:story:123</guid><category domain="https://publisher.example/topics">Web3</category>
        <enclosure url="https://publisher.example/audio.mp3" type="audio/mpeg" length="1234"/>
        <media:thumbnail url="https://publisher.example/thumb.jpg" width="640" height="360"/>
        <description>Summary</description></item></channel></rss>"""
        response = {"requested_url":"https://publisher.example/feed","final_url":"https://publisher.example/rss",
                    "http_status":200,"headers":{"etag":'"abc"'}}
        def fake_get(*args, **kwargs):
            kwargs["response_metadata"].update(response)
            return rss, "https://publisher.example/rss"
        with patch("sssbot.rss._get_bytes", side_effect=fake_get):
            item = collect_feed({"name":"Metadata","url":"https://publisher.example/feed"}, {})[0]
        self.assertEqual(item["configured_feed_url"], "https://publisher.example/feed")
        self.assertEqual(item["metadata"]["identity"]["guid"], "urn:story:123")
        self.assertTrue(item["raw_entry"])
        self.assertEqual(item["categories"][0]["term"], "Web3")
        self.assertEqual(item["enclosures"][0]["type"], "audio/mpeg")
        self.assertIn("media_thumbnail", item["media"])
        self.assertEqual(item["feed_http_response"]["headers"]["etag"], '"abc"')
        self.assertEqual(item["feed_metadata"]["language"], "en-gb")

    def test_feed_http_response_metadata_is_captured(self):
        response = MagicMock()
        response.body=b"<rss/>"; response.url="https://example.com/feed"
        response.requested_url="https://example.com/feed"; response.status_code=200
        response.headers={"etag":'"v1"',"content-type":"application/rss+xml"}; response.from_cache=False
        transport=MagicMock(); transport.__enter__.return_value=transport; transport.get.return_value=response
        metadata={}
        with patch("sssbot.rss._validate_url"), patch("sssbot.rss.DomainManager"), patch("sssbot.rss.HTTPXTransport", return_value=transport):
            _get_bytes("https://example.com/feed",timeout=5,max_bytes=1000,max_redirects=1,require_https=True,response_metadata=metadata)
        self.assertEqual(metadata["headers"]["etag"], '"v1"')
        self.assertEqual(metadata["http_status"], 200)

    def test_disabled_feed_is_not_collected(self):
        config={"defaults":{},"feeds":[{"name":"Disabled","url":"https://example.com/rss","enabled":False}]}
        with patch("sssbot.rss.collect_feed") as collector:
            items,outcomes=collect_feed_results(config)
        self.assertEqual(items,[])
        self.assertEqual(outcomes[0]["status"],"disabled")
        collector.assert_not_called()

    def test_example_config_is_valid_json(self):
        config_path = Path(__file__).parents[1] / "feeds.example.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertIsInstance(config["feeds"], list)
        self.assertIn("state_db", config["defaults"])

    def test_http_engine_rate_limit_is_reported_as_deferred(self):
        transport = MagicMock()
        transport.__enter__.return_value = transport
        transport.get.side_effect = AcquisitionDeferred("limited.example: cooldown active")
        with patch("sssbot.rss._validate_url"), patch("sssbot.rss.DomainManager"), patch("sssbot.rss.HTTPXTransport", return_value=transport):
            with self.assertRaises(AcquisitionDeferred) as caught:
                _get_bytes("https://limited.example/feed", timeout=5, max_bytes=1000,
                           max_redirects=1, require_https=True)
        self.assertIn("cooldown", str(caught.exception))
        transport.get.assert_called_once()
        transport.__exit__.assert_called_once()

    def test_collection_reports_deferred_feed_as_structured_failure(self):
        config = {"defaults": {}, "feeds": [{"name": "Deferred source", "url": "https://example.com/rss"}]}
        with patch("sssbot.rss.collect_feed", side_effect=AcquisitionDeferred("cooldown")):
            items, outcomes = collect_feed_results(config)
        self.assertEqual(items, [])
        self.assertEqual(outcomes[0]["status"], "deferred")
        self.assertEqual(outcomes[0]["feed"], "Deferred source")
        self.assertEqual(outcomes[0]["error"], "cooldown")

    def test_collection_reports_empty_success_distinctly(self):
        config = {"defaults": {}, "feeds": [{"name": "Empty source", "url": "https://example.com/rss"}]}
        with patch("sssbot.rss.collect_feed", return_value=[]):
            items, outcomes = collect_feed_results(config)
        self.assertEqual(items, [])
        self.assertEqual(outcomes[0], {"feed": "Empty source", "status": "success", "items": 0})


if __name__ == "__main__":
    unittest.main()
