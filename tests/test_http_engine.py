import ipaddress
import tempfile
import unittest
import ssl
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from sssbot.domain_manager import AcquisitionDeferred, DomainManager
from sssbot.dns_resolver import ResolvedTarget, PublicDNSResolver, UnsafeAddress
from sssbot.http_engine import HTTPResult, UnsafeURL, UnsupportedContentEncoding, _validate_content_encoding, _DeadlineSyncStream, _DeadlineAsyncStream, _Controller, _PinnedSyncBackend, _PinnedAsyncBackend, HTTPXTransport, AsyncHTTPXTransport, validate_public_url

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

class DNSAddressValidationTests(unittest.TestCase):
    def test_ipv4_compatible_ipv6_destinations_are_rejected(self):
        # The deprecated ::/96 format can encode IPv4 loopback or public IPv4.
        # Reject the format rather than trusting its outer IPv6 classification.
        for address in ("::7f00:1", "::808:808"):
            with self.subTest(address=address):
                with self.assertRaises(UnsafeAddress):
                    PublicDNSResolver.validate_public_addresses((address,))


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


class InjectedResolverSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = DomainManager(str(Path(self.tmp.name) / "state.sqlite"),
                                     {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10})
    def tearDown(self):
        self.tmp.cleanup()

    def test_custom_resolver_private_address_rejected_before_reservation(self):
        class MaliciousResolver:
            def resolve(self, hostname, port):
                return ResolvedTarget(hostname, port, ("127.0.0.1",), 9999999999)
        controller = _Controller(self.manager, dns_resolver=MaliciousResolver())
        with self.assertRaises(UnsafeURL):
            controller.reserve("https://example.com/")
        self.assertEqual(self.manager.domain_for("https://example.com/"), "example.com")
        self.assertFalse(self.manager.get_cache("https://example.com/"))

    def test_custom_resolver_wrong_hostname_or_port_rejected(self):
        class WrongTargetResolver:
            def resolve(self, hostname, port):
                return ResolvedTarget("attacker.example", port, ("93.184.216.34",), 9999999999)
        controller = _Controller(self.manager, dns_resolver=WrongTargetResolver())
        with self.assertRaises(UnsafeURL):
            controller.reserve("https://example.com/")


class HTTPXPoolIntegrationTests(unittest.TestCase):
    class Handler(BaseHTTPRequestHandler):
        observed_host = None
        def do_GET(self):
            type(self).observed_host = self.headers.get("Host")
            body = b"pool-integration-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cert_path = str(Path(self.tmp.name) / "server.crt")
        key_path = str(Path(self.tmp.name) / "server.key")
        if not shutil.which("openssl"):
            self.skipTest("OpenSSL is required for the local TLS integration test")
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
            "-nodes", "-keyout", key_path, "-out", self.cert_path,
            "-days", "2", "-subj", "/CN=example.test",
            "-addext", "subjectAltName=DNS:example.test",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
            "-addext", "extendedKeyUsage=serverAuth",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.Handler)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(self.cert_path, key_path)
        def record_sni(_ssl_socket, server_name, _context):
            self.Handler.observed_sni = server_name
        server_context.set_servername_callback(record_sni)
        self.server.socket = server_context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.Handler.observed_host = None
        self.Handler.observed_sni = None
        self.manager = DomainManager(str(Path(self.tmp.name) / "state.sqlite"),
                                     {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10})
        self.target = ResolvedTarget("example.test", self.port, ("93.184.216.34",), 9999999999)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def test_sync_httpx_pool_uses_pinned_backend_and_preserves_host(self):
        import httpcore
        original = httpcore.SyncBackend.connect_tcp
        seen = []
        def mapped_connect(backend, host, port, timeout=None, local_address=None, socket_options=None):
            seen.append((host, port))
            return original(backend, "127.0.0.1", port, timeout, local_address, socket_options)
        transport = HTTPXTransport(self.manager, http2=False, require_https=False)
        with patch.object(httpcore.SyncBackend, "connect_tcp", mapped_connect), \
             patch("httpx._transports.default.create_ssl_context",
                   side_effect=lambda *a, **k: ssl.create_default_context(cafile=self.cert_path)):
            response = transport._send("GET", f"https://example.test:{self.port}/probe", {}, self.target)
            try:
                self.assertEqual(response.read(), b"pool-integration-ok")
            finally:
                transport._close(response)
        self.assertEqual(seen, [("93.184.216.34", self.port)])
        self.assertEqual(self.Handler.observed_host, f"example.test:{self.port}")
        self.assertEqual(self.Handler.observed_sni, "example.test")

    def test_async_httpx_pool_uses_pinned_backend_and_preserves_host(self):
        import asyncio
        import httpcore
        original = httpcore.AnyIOBackend.connect_tcp
        seen = []
        async def mapped_connect(backend, host, port, timeout=None, local_address=None, socket_options=None):
            seen.append((host, port))
            return await original(backend, "127.0.0.1", port, timeout, local_address, socket_options)
        async def run():
            transport = AsyncHTTPXTransport(self.manager, http2=False, require_https=False)
            with patch.object(httpcore.AnyIOBackend, "connect_tcp", mapped_connect), \
                 patch("httpx._transports.default.create_ssl_context",
                       side_effect=lambda *a, **k: ssl.create_default_context(cafile=self.cert_path)):
                response = await transport._send("GET", f"https://example.test:{self.port}/probe", {}, self.target)
                try:
                    self.assertEqual(await response.aread(), b"pool-integration-ok")
                finally:
                    await transport._close(response)
        asyncio.run(run())
        self.assertEqual(seen, [("93.184.216.34", self.port)])
        self.assertEqual(self.Handler.observed_host, f"example.test:{self.port}")
        self.assertEqual(self.Handler.observed_sni, "example.test")



class DeadlineAndEncodingTests(unittest.TestCase):
    def test_compressed_content_encodings_are_rejected(self):
        for encoding in ("gzip", "br", "gzip, br"):
            with self.subTest(encoding=encoding):
                with self.assertRaises(UnsupportedContentEncoding):
                    _validate_content_encoding({"content-encoding": encoding})

    def test_identity_or_missing_content_encoding_is_allowed(self):
        _validate_content_encoding({})
        _validate_content_encoding({"content-encoding": "identity"})

    def test_sync_stream_clamps_io_timeout_to_absolute_deadline(self):
        class Stream:
            timeout = None
            def read(self, size, timeout=None):
                self.timeout = timeout
                return b"x"
            def write(self, data, timeout=None):
                self.timeout = timeout
            def get_extra_info(self, info): return None
            def close(self): pass
        stream = Stream()
        deadline = time.monotonic() + 0.2
        wrapped = _DeadlineSyncStream(stream, deadline)
        wrapped.read(1, timeout=10)
        self.assertGreater(stream.timeout, 0)
        self.assertLessEqual(stream.timeout, 0.2)
        time.sleep(0.21)
        with self.assertRaises(Exception):
            wrapped.read(1, timeout=10)

    def test_async_stream_clamps_io_timeout_to_absolute_deadline(self):
        import asyncio
        class Stream:
            timeout = None
            async def read(self, size, timeout=None):
                self.timeout = timeout
                return b"x"
            async def write(self, data, timeout=None):
                self.timeout = timeout
            def get_extra_info(self, info): return None
            async def aclose(self): pass
        async def run():
            stream = Stream()
            deadline = time.monotonic() + 0.2
            wrapped = _DeadlineAsyncStream(stream, deadline)
            await wrapped.read(1, timeout=10)
            self.assertGreater(stream.timeout, 0)
            self.assertLessEqual(stream.timeout, 0.2)
            await asyncio.sleep(0.21)
            with self.assertRaises(Exception):
                await wrapped.read(1, timeout=10)
        asyncio.run(run())


class AsyncDNSOffloadTests(unittest.TestCase):
    def test_async_resolver_does_not_block_event_loop(self):
        import asyncio

        class SlowResolver:
            def resolve(self, hostname, port):
                time.sleep(0.15)
                return ResolvedTarget(hostname, port, ("93.184.216.34",), 9999999999)

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                manager = DomainManager(
                    str(Path(tmp) / "async-dns.sqlite"),
                    {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10},
                )
                controller = _Controller(manager, dns_resolver=SlowResolver())
                ticks = 0

                async def heartbeat():
                    nonlocal ticks
                    end = asyncio.get_running_loop().time() + 0.12
                    while asyncio.get_running_loop().time() < end:
                        ticks += 1
                        await asyncio.sleep(0.01)

                await asyncio.gather(
                    controller.reserve_async("https://slow-dns.example/"),
                    heartbeat(),
                )
                self.assertGreaterEqual(ticks, 5)

        asyncio.run(run())


class RedirectFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = DomainManager(
            str(Path(self.tmp.name) / "redirect.sqlite"),
            {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10},
        )
        self.transport = HTTPXTransport(
            self.manager, http2=False, require_https=True,
            dns_resolver=_FakeDNSResolver(), max_redirects=4,
        )

    def tearDown(self):
        self.transport.close()
        self.tmp.cleanup()

    class Response:
        def __init__(self, status, headers=None):
            self.status_code = status
            self.headers = headers or {}

    @staticmethod
    def chunks(_response):
        return iter(())

    @staticmethod
    def close(_response):
        pass

    def test_each_redirect_hop_is_resolved_and_sent_separately(self):
        responses = [
            self.Response(301, {"location": "https://second.example/next"}),
            self.Response(302, {"location": "https://third.example/final"}),
            self.Response(200, {"content-type": "text/plain"}),
        ]
        sent = []
        def send(method, url, headers, target, deadline):
            sent.append((url, target.hostname, deadline))
            return responses.pop(0)
        result = self.transport._fetch(
            "https://first.example/start", "GET", send,
            self.chunks, self.close,
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual([x[1] for x in sent],
                         ["first.example", "second.example", "third.example"])
        self.assertTrue(all(x[2] == sent[0][2] for x in sent))

    def test_redirect_to_private_resolution_is_blocked_before_second_send(self):
        responses = [self.Response(302, {"location": "https://mixed.example/private"})]
        sent = []
        def send(method, url, headers, target, deadline):
            sent.append(url)
            return responses.pop(0)
        with self.assertRaises(UnsafeURL):
            self.transport._fetch(
                "https://first.example/start", "GET", send,
                self.chunks, self.close,
            )
        self.assertEqual(len(sent), 1)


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
