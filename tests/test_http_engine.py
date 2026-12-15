import ipaddress
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from sssbot.domain_manager import AcquisitionDeferred, DomainManager
from sssbot.dns_resolver import ResolvedTarget
from sssbot.http_engine import HTTPResult, UnsafeURL, _Controller, _PinnedSyncBackend, _PinnedAsyncBackend, validate_public_url

class _FakeDNSResolver:
    def resolve(self, hostname, port):
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if literal is not None:
            from sssbot.dns_resolver import UnsafeAddress
            if not literal.is_global:
                raise UnsafeAddress("non-public literal")
            return ResolvedTarget(str(literal), port, (str(literal),), 9999999999)
        if hostname == "mixed.example":
            from sssbot.dns_resolver import UnsafeAddress
            raise UnsafeAddress("private answer")
        if hostname == "localhost" or hostname == "127.0.0.1":
            from sssbot.dns_resolver import UnsafeAddress
            raise UnsafeAddress("loopback")
        return ResolvedTarget(hostname.lower().rstrip("."), port, ("93.184.216.34",), 9999999999)


class URLTests(unittest.TestCase):
    def test_https_required(self):
        with self.assertRaises(UnsafeURL): validate_public_url("http://example.com")
    def test_credentials_rejected(self):
        with self.assertRaises(UnsafeURL): validate_public_url("https://u:p@example.com")
    def test_nonstandard_port_rejected(self):
        with self.assertRaises(UnsafeURL): validate_public_url("https://example.com:8443")
    def test_localhost_rejected(self):
        with self.assertRaises(UnsafeURL): validate_public_url("https://localhost", resolver=_FakeDNSResolver())
    def test_private_ip_rejected(self):
        with self.assertRaises(UnsafeURL): validate_public_url("https://127.0.0.1", resolver=_FakeDNSResolver())
    def test_public_dns_and_fragment_normalisation(self):
        self.assertEqual(validate_public_url("https://example.com/a#x", resolver=_FakeDNSResolver()),"https://example.com/a")
    def test_mixed_public_private_dns_rejected(self):
        with self.assertRaises(UnsafeURL):
            validate_public_url("https://mixed.example", resolver=_FakeDNSResolver())

class PinnedBackendTests(unittest.TestCase):
    def setUp(self):
        self.target = ResolvedTarget(
            "example.com", 443, ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"), 9999999999
        )

    def test_sync_backend_connects_to_validated_ip_not_hostname(self):
        backend = _PinnedSyncBackend(self.target)
        backend._backend.connect_tcp = MagicMock(return_value=object())
        backend.connect_tcp("EXAMPLE.COM.", 443)
        backend._backend.connect_tcp.assert_called_once_with(
            "93.184.216.34", 443, None, None, None
        )

    def test_sync_backend_rejects_unexpected_origin(self):
        import httpcore
        backend = _PinnedSyncBackend(self.target)
        with self.assertRaises(httpcore.ConnectError):
            backend.connect_tcp("attacker.example", 443)

    def test_async_backend_connects_to_validated_ip_not_hostname(self):
        import asyncio
        async def run():
            backend = _PinnedAsyncBackend(self.target)
            backend._backend.connect_tcp = AsyncMock(return_value=object())
            await backend.connect_tcp("example.com", 443)
            backend._backend.connect_tcp.assert_awaited_once_with(
                "93.184.216.34", 443, None, None, None
            )
        asyncio.run(run())


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=str(Path(self.tmp.name)/"state.sqlite")
        self.manager=DomainManager(self.db,{"minimum_interval_seconds":0,"maximum_requests_per_hour":10})
        self.policy={"minimum_interval_seconds":0,"maximum_requests_per_hour":10}
        self.controller=_Controller(self.manager,max_bytes=10,domain_policy=self.policy,dns_resolver=_FakeDNSResolver())
    def tearDown(self): self.tmp.cleanup()
    def test_minimum_interval_deferral_has_structured_local_cooldown(self):
        url = "https://example.com/interval"
        policy = {"minimum_interval_seconds": 60, "maximum_requests_per_hour": 10}
        self.manager.reserve(url, overrides=policy)
        self.manager.release(url)
        controller = _Controller(self.manager, domain_policy=policy, dns_resolver=_FakeDNSResolver())
        with self.assertRaises(AcquisitionDeferred) as caught:
            controller.reserve(url)
        self.assertEqual(caught.exception.domain, "example.com")
        self.assertEqual(caught.exception.cooldown_source, "minimum_request_interval")
        self.assertGreaterEqual(caught.exception.cooldown_seconds, 1)
        self.assertLessEqual(caught.exception.cooldown_seconds, 60)

    def test_result_text(self):
        r=HTTPResult("https://x","https://x",200,{"content-type":"text/html; charset=utf-8"},b"hello")
        self.assertEqual(r.text,"hello")
    def test_redirect_host_allowlist_accepts_publisher_subdomains_only(self):
        controller = _Controller(self.manager, allowed_redirect_hosts=["publisher.example"])
        controller.check_redirect_host("https://www.publisher.example/story")
        with self.assertRaises(UnsafeURL):
            controller.check_redirect_host("https://publisher.example.attacker.test/story")
    def test_conditional_headers(self):
        self.manager.put_cache("https://example.com/x","https://example.com/x",b"old",{"ETag":'"v1"',"Last-Modified":"y"})
        h=self.controller.headers("https://example.com/x","GET")
        self.assertEqual(h["If-None-Match"],'"v1"')
        self.assertIn("If-Modified-Since",h)
    def test_304_reuses_cached_body(self):
        self.manager.put_cache("https://example.com/x","https://example.com/x",b"cached",{"ETag":'"v1"'})
        result=self.controller.finish("https://example.com/x","https://example.com/x",304,{},b"","GET")
        self.assertTrue(result.from_cache)
        self.assertEqual(result.body,b"cached")
    def test_429_reports_publisher_retry_after_and_enforces_cooldown(self):
        url = "https://limited.example/feed"
        self.manager.reserve(url)
        with self.assertRaises(AcquisitionDeferred) as caught:
            self.controller.finish(url, url, 429, {"retry-after": "120"}, b"", "GET")
        self.assertIn("Retry-After is 120 seconds", str(caught.exception))
        self.assertEqual(caught.exception.domain, "limited.example")
        self.assertEqual(caught.exception.cooldown_seconds, 120)
        self.assertEqual(caught.exception.cooldown_source, "publisher_retry_after")
        self.assertEqual(caught.exception.publisher_retry_after_seconds, 120)
        self.assertTrue(caught.exception.retry_after_header_present)
        allowed, reason = self.manager.reserve(url)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)

    def test_429_without_retry_after_reports_configured_backoff(self):
        url = "https://limited.example/no-header"
        self.manager.reserve(url)
        with self.assertRaises(AcquisitionDeferred) as caught:
            self.controller.finish(url, url, 429, {}, b"", "GET")
        self.assertIn("configured backoff", str(caught.exception))
        self.assertEqual(caught.exception.cooldown_source, "configured_backoff")
        self.assertEqual(caught.exception.cooldown_seconds, self.manager.policy["backoff_base_seconds"])
        self.assertIsNone(caught.exception.publisher_retry_after_seconds)
        self.assertFalse(caught.exception.retry_after_header_present)

    def test_429_invalid_retry_after_uses_configured_fallback(self):
        url = "https://limited.example/invalid-header"
        self.manager.reserve(url)
        with self.assertRaises(AcquisitionDeferred) as caught:
            self.controller.finish(url, url, 429, {"retry-after": "not-a-date"}, b"", "GET")
        self.assertEqual(caught.exception.cooldown_source, "configured_backoff")
        self.assertTrue(caught.exception.retry_after_header_present)
        self.assertIsNone(caught.exception.publisher_retry_after_seconds)

    def test_304_without_cache_fails(self):
        with self.assertRaises(Exception):
            self.controller.finish("https://example.com/no-cache","https://example.com/no-cache",304,{},b"","GET")

if __name__=="__main__": unittest.main()
