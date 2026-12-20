"""Safe, policy-governed HTTP transports for SSSBOT."""
from __future__ import annotations
import asyncio
import re
import time
from .dns_resolver import PublicDNSResolver, DNSResolutionError
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlsplit, urlunsplit
from .domain_manager import AcquisitionDeferred, DomainManager, retry_after_seconds

class HTTPTransportError(RuntimeError): pass
class UnsafeURL(HTTPTransportError): pass
class ResponseTooLarge(HTTPTransportError): pass
class UnsupportedContentEncoding(HTTPTransportError): pass

class HTTPStatusError(HTTPTransportError):
    def __init__(self, status_code: int, url: str):
        self.status_code, self.url = status_code, url
        super().__init__(f"HTTP {status_code} from {url}")

@dataclass(frozen=True)
class HTTPResult:
    requested_url: str
    url: str
    status_code: int
    headers: dict[str, str]
    body: bytes
    from_cache: bool = False
    @property
    def text(self) -> str:
        charset = "utf-8"
        for part in self.headers.get("content-type", "").split(";")[1:]:
            key, sep, value = part.strip().partition("=")
            if key.lower() == "charset" and sep:
                charset = value.strip().strip('"')
        try: return self.body.decode(charset, errors="replace")
        except LookupError: return self.body.decode("utf-8", errors="replace")

_DEFAULT_DNS_RESOLVER = PublicDNSResolver()

def validate_public_url(
    url: str, *, require_https: bool = True,
    resolver: PublicDNSResolver | None = None, resolve: bool = True,
) -> str:
    """Validate URL syntax and, by default, resolve/reject non-public destinations."""
    if not isinstance(url, str) or len(url) > 2048:
        raise UnsafeURL("Invalid or oversized URL")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURL(f"Malformed URL: {exc}") from exc
    scheme = parsed.scheme.lower()
    schemes = {"https"} if require_https else {"https", "http"}
    if scheme not in schemes:
        raise UnsafeURL("URL scheme is not permitted")
    if not parsed.hostname or parsed.username or parsed.password:
        raise UnsafeURL("Hostname required; URL credentials forbidden")
    if port not in (None, 80, 443):
        raise UnsafeURL("Non-standard ports are blocked")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise UnsafeURL("Local hostnames are blocked")
    normalised = urlunsplit((scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))
    if resolve:
        try:
            (resolver or _DEFAULT_DNS_RESOLVER).resolve(
                host, port or (443 if scheme == "https" else 80)
            )
        except DNSResolutionError as exc:
            raise UnsafeURL(f"Unsafe or unresolvable destination: {exc}") from exc
    return normalised

class _Controller:
    def __init__(self, manager: DomainManager, *, timeout=20.0, connect_timeout=5.0,
                 max_bytes=10*1024*1024, max_redirects=5, require_https=True,
                 domain_policy=None, allowed_redirect_hosts=None, dns_resolver=None, user_agent="SSSBOT/1.0 (+https://github.com/jamesiswfh/super-scraper-beta; responsible research acquisition)"):
        if timeout <= 0 or connect_timeout <= 0 or max_bytes < 1 or max_redirects < 0: raise ValueError("Invalid HTTP engine limits")
        self.manager, self.timeout, self.connect_timeout = manager, timeout, connect_timeout
        self.max_bytes, self.max_redirects, self.require_https = max_bytes, max_redirects, require_https
        self.domain_policy, self.user_agent = domain_policy, user_agent
        self.dns_resolver = dns_resolver or _DEFAULT_DNS_RESOLVER
        self.allowed_redirect_hosts = tuple(str(x).lower().rstrip(".") for x in (allowed_redirect_hosts or ()))
    def headers(self, url, method):
        h = {"User-Agent":self.user_agent,"Accept":"text/html,application/xhtml+xml,application/xml,text/xml,text/plain,*/*;q=0.5","Accept-Encoding":"identity"}
        if method == "GET":
            c = self.manager.get_cache(url)
            if c:
                if c.get("etag"): h["If-None-Match"] = c["etag"]
                if c.get("last_modified"): h["If-Modified-Since"] = c["last_modified"]
        return h
    def check_redirect_host(self, url):
        if not self.allowed_redirect_hosts:
            return
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        if not any(host == allowed or host.endswith("." + allowed) for allowed in self.allowed_redirect_hosts):
            raise UnsafeURL(f"Redirect host {host!r} is outside the configured publisher allowlist")
    def resolve_target(self, url, *, deadline=None):
        """Resolve and validate a destination without reserving its request budget."""
        validate_public_url(url, require_https=self.require_https, resolve=False)
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            if isinstance(self.dns_resolver, PublicDNSResolver):
                target = self.dns_resolver.resolve(host, port, deadline=deadline)
            else:
                target = self.dns_resolver.resolve(host, port)
            expected_host = PublicDNSResolver._normalise_hostname(host)
            if target.hostname != expected_host or target.port != port:
                raise DNSResolutionError("DNS resolver returned a target for a different hostname or port")
            # Do not trust injected/custom resolvers to enforce the destination policy.
            # Revalidate every address immediately before reserving and connecting.
            addresses = PublicDNSResolver.validate_public_addresses(target.addresses)
            if addresses != target.addresses:
                target = type(target)(expected_host, port, addresses, target.expires_at)
            return target
        except (DNSResolutionError, AttributeError, TypeError) as exc:
            raise UnsafeURL(f"Unsafe or unresolvable destination: {exc}") from exc

    def _reserve_budget(self, url, target, *, redirect=False):
        if redirect:
            ok, reason = self.manager.reserve_redirect(url, overrides=self.domain_policy)
        else:
            ok, reason = self.manager.reserve(url, overrides=self.domain_policy)
        if not ok:
            domain = self.manager.domain_for(url)
            interval_wait = re.fullmatch(r"minimum request interval; retry in (\d+) seconds", reason)
            if interval_wait:
                raise AcquisitionDeferred(
                    f"{domain}: {reason}", domain=domain,
                    cooldown_seconds=int(interval_wait.group(1)),
                    cooldown_source="minimum_request_interval",
                )
            raise AcquisitionDeferred(f"{domain}: {reason}", domain=domain)
        return target

    def reserve(self, url, *, redirect=False, deadline=None):
        target = self.resolve_target(url, deadline=deadline)
        return self._reserve_budget(url, target, redirect=redirect)

    async def reserve_async(self, url, *, redirect=False, deadline=None):
        """Resolve DNS off the event loop, then reserve the budget synchronously."""
        target = await asyncio.to_thread(self.resolve_target, url, deadline=deadline)
        return self._reserve_budget(url, target, redirect=redirect)
    def finish(self, original, current, status, headers, body, method):
        if status == 304 and method == "GET":
            self.manager.complete(current,status,headers,overrides=self.domain_policy)
            cached = self.manager.get_cache(original)
            if not cached: raise HTTPTransportError("304 received without cached body")
            return HTTPResult(original,cached["final_url"],200,headers,bytes(cached["body"]),True)
        retry_after = retry_after_seconds(headers.get("retry-after")) if status == 429 else None
        self.manager.complete(current,status,headers,overrides=self.domain_policy)
        if status == 429:
            domain = self.manager.domain_for(current)
            effective_policy = {**self.manager.policy, **(self.domain_policy or {})}
            cooldown = retry_after if retry_after is not None else int(effective_policy["backoff_base_seconds"])
            source = "publisher_retry_after" if retry_after is not None else "configured_backoff"
            detail = (
                f"HTTP 429 rate limited by {domain}; publisher Retry-After is {retry_after} seconds"
                if retry_after is not None
                else f"HTTP 429 rate limited by {domain}; domain cooldown applied using configured backoff ({cooldown} seconds)"
            )
            raise AcquisitionDeferred(
                detail, domain=domain, cooldown_seconds=cooldown,
                cooldown_source=source,
                publisher_retry_after_seconds=retry_after,
                retry_after_header_present="retry-after" in headers,
            )
        if status in (401,403): raise HTTPStatusError(status,current)
        if status < 200 or status >= 300: raise HTTPStatusError(status,current)
        if method == "GET": self.manager.put_cache(original,current,body,headers)
        return HTTPResult(original,current,status,headers,body)
    def fail(self,url,exc): self.manager.fail(url,f"{type(exc).__name__}: {exc}",overrides=self.domain_policy)


def _check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("Total HTTP request deadline exceeded")


def _bounded_timeout(deadline: float, timeout: float | None, *, phase: str):
    import httpcore
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        error = httpcore.ConnectTimeout if phase == "connect" else (
            httpcore.WriteTimeout if phase == "write" else httpcore.ReadTimeout
        )
        raise error("Total HTTP request deadline exceeded")
    return remaining if timeout is None else min(float(timeout), remaining)


class _DeadlineSyncStream:
    """Clamp every socket operation, including TLS, to one absolute deadline."""
    def __init__(self, stream, deadline: float):
        self._stream, self._deadline = stream, deadline
    def read(self, max_bytes: int, timeout: float | None = None):
        return self._stream.read(max_bytes, _bounded_timeout(self._deadline, timeout, phase="read"))
    def write(self, buffer: bytes, timeout: float | None = None):
        return self._stream.write(buffer, _bounded_timeout(self._deadline, timeout, phase="write"))
    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = self._stream.start_tls(ssl_context, server_hostname,
            _bounded_timeout(self._deadline, timeout, phase="connect"))
        return _DeadlineSyncStream(stream, self._deadline)
    def get_extra_info(self, info: str):
        return self._stream.get_extra_info(info)
    def close(self):
        return self._stream.close()


class _DeadlineAsyncStream:
    """Async equivalent of _DeadlineSyncStream."""
    def __init__(self, stream, deadline: float):
        self._stream, self._deadline = stream, deadline
    async def read(self, max_bytes: int, timeout: float | None = None):
        return await self._stream.read(max_bytes, _bounded_timeout(self._deadline, timeout, phase="read"))
    async def write(self, buffer: bytes, timeout: float | None = None):
        return await self._stream.write(buffer, _bounded_timeout(self._deadline, timeout, phase="write"))
    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = await self._stream.start_tls(ssl_context, server_hostname,
            _bounded_timeout(self._deadline, timeout, phase="connect"))
        return _DeadlineAsyncStream(stream, self._deadline)
    def get_extra_info(self, info: str):
        return self._stream.get_extra_info(info)
    async def aclose(self):
        return await self._stream.aclose()


def _validate_content_encoding(headers: dict[str, str]) -> None:
    encoding = headers.get("content-encoding", "").strip().lower()
    if encoding and encoding != "identity":
        raise UnsupportedContentEncoding(
            f"Compressed HTTP responses are not accepted (Content-Encoding: {encoding})"
        )


class _SyncBase:
    def __init__(self, manager, **opts): self.c = _Controller(manager, **opts)
    def _fetch(self,url,method,send,iter_chunks,close):
        if method not in ("GET","HEAD"): raise ValueError("Only GET and HEAD are supported")
        deadline = time.monotonic() + self.c.timeout
        original = validate_public_url(url,require_https=self.c.require_https,resolve=False); current=original
        for hop in range(self.c.max_redirects+1):
            _check_deadline(deadline)
            target = self.c.reserve(current, redirect=hop > 0, deadline=deadline); response=None
            try:
                _check_deadline(deadline)
                response=send(method,current,self.c.headers(original,method),target,deadline)
                status=int(response.status_code); headers={str(k).lower():str(v) for k,v in response.headers.items()}
                if status in (301,302,303,307,308):
                    location=headers.get("location")
                    self.c.manager.complete(current,status,headers,overrides=self.c.domain_policy)
                    if not location: raise HTTPTransportError("Redirect missing Location")
                    if hop >= self.c.max_redirects: raise HTTPTransportError("Redirect limit reached")
                    current=validate_public_url(urljoin(current,location),require_https=self.c.require_https,resolve=False); self.c.check_redirect_host(current); continue
                if status == 304: return self.c.finish(original,current,status,headers,b"",method)
                body=bytearray()
                if method=="GET":
                    _validate_content_encoding(headers)
                    size=headers.get("content-length")
                    if size:
                        try:
                            if int(size)>self.c.max_bytes: raise ResponseTooLarge("Content-Length exceeds response limit")
                        except ValueError: pass
                    for chunk in iter_chunks(response):
                        _check_deadline(deadline)
                        body.extend(chunk)
                        if len(body)>self.c.max_bytes: raise ResponseTooLarge("Response exceeds configured limit")
                _check_deadline(deadline)
                return self.c.finish(original,current,status,headers,bytes(body),method)
            except (ResponseTooLarge, UnsupportedContentEncoding) as exc:
                self.c.manager.release(current, detail=str(exc)); raise
            except (AcquisitionDeferred,HTTPStatusError,HTTPTransportError): raise
            except Exception as exc:
                self.c.fail(current,exc); raise HTTPTransportError(f"{type(exc).__name__}: {exc}") from exc
            finally:
                if response is not None: close(response)
        raise HTTPTransportError("Redirect processing failed")
    def __enter__(self): return self
    def __exit__(self,*args): self.close()

class _PinnedSyncBackend:
    """httpcore backend that connects only to the already-vetted address set."""
    def __init__(self, target, deadline: float | None = None):
        import httpcore
        self._backend = httpcore.SyncBackend()
        self._target = target
        self._deadline = deadline
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        import httpcore
        if host.encode("idna").decode("ascii").lower().rstrip(".") != self._target.hostname or port != self._target.port:
            raise httpcore.ConnectError("Connection target differs from validated DNS target")
        last_error = None
        for address in self._target.addresses:
            try:
                stream = self._backend.connect_tcp(
                    address, port,
                    _bounded_timeout(self._deadline, timeout, phase="connect") if self._deadline is not None else timeout,
                    local_address, socket_options,
                )
                return _DeadlineSyncStream(stream, self._deadline) if self._deadline is not None else stream
            except Exception as exc:
                last_error = exc
        raise httpcore.ConnectError(f"Could not connect to any validated address: {last_error}")
    def connect_unix_socket(self, *args, **kwargs):
        raise RuntimeError("Unix sockets are not permitted")
    def sleep(self, seconds):
        return self._backend.sleep(seconds)


class _PinnedAsyncBackend:
    """Async httpcore backend pinned to the validated address set."""
    def __init__(self, target, deadline: float | None = None):
        import httpcore
        self._backend = httpcore.AnyIOBackend()
        self._target = target
        self._deadline = deadline
    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        import httpcore
        if host.lower().rstrip(".") != self._target.hostname or port != self._target.port:
            raise httpcore.ConnectError("Connection target differs from validated DNS target")
        last_error = None
        for address in self._target.addresses:
            try:
                stream = await self._backend.connect_tcp(
                    address, port,
                    _bounded_timeout(self._deadline, timeout, phase="connect") if self._deadline is not None else timeout,
                    local_address, socket_options,
                )
                return _DeadlineAsyncStream(stream, self._deadline) if self._deadline is not None else stream
            except Exception as exc:
                last_error = exc
        raise httpcore.ConnectError(f"Could not connect to any validated address: {last_error}")
    async def connect_unix_socket(self, *args, **kwargs):
        raise RuntimeError("Unix sockets are not permitted")
    async def sleep(self, seconds):
        return await self._backend.sleep(seconds)


class HTTPXTransport(_SyncBase):
    """Synchronous HTTPX transport with per-request DNS-pinned connections."""
    def __init__(self, manager, *, http2=True, **opts):
        super().__init__(manager, **opts)
        self.http2 = http2
        self._closed = False
    def _send(self, method, url, headers, target, deadline=None):
        import httpx
        deadline = deadline if deadline is not None else time.monotonic() + self.c.timeout
        transport = httpx.HTTPTransport(
            http2=self.http2, verify=True, trust_env=False,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            retries=0,
        )
        # HTTPX delegates sockets to httpcore. Replacing the backend here pins the
        # TCP peer while httpcore retains the URL hostname for Host and TLS SNI.
        transport._pool._network_backend = _PinnedSyncBackend(target, deadline)
        client = httpx.Client(
            transport=transport, follow_redirects=False,
            timeout=httpx.Timeout(self.c.timeout, connect=self.c.connect_timeout),
        )
        try:
            response = client.send(client.build_request(method, url, headers=headers), stream=True)
            response._sss_client = client
            return response
        except Exception:
            client.close()
            raise
    @staticmethod
    def _chunks(response):
        return response.iter_raw(chunk_size=65536)
    @staticmethod
    def _close(response):
        try:
            response.close()
        finally:
            response._sss_client.close()
    def get(self, url):
        if self._closed: raise RuntimeError("Transport is closed")
        return self._fetch(url, "GET", self._send, self._chunks, self._close)
    def head(self, url):
        if self._closed: raise RuntimeError("Transport is closed")
        return self._fetch(url, "HEAD", self._send, self._chunks, self._close)
    def close(self):
        self._closed = True

class _AsyncBase:
    def __init__(self,manager,**opts): self.c=_Controller(manager,**opts)
    async def _fetch(self,url,method,send,iter_chunks,close):
        if method not in ("GET","HEAD"): raise ValueError("Only GET and HEAD are supported")
        deadline = time.monotonic() + self.c.timeout
        original=validate_public_url(url,require_https=self.c.require_https,resolve=False); current=original
        for hop in range(self.c.max_redirects+1):
            _check_deadline(deadline)
            target = await self.c.reserve_async(current, redirect=hop > 0, deadline=deadline); response=None
            try:
                _check_deadline(deadline)
                response=await send(method,current,self.c.headers(original,method),target,deadline)
                status=int(response.status); headers={str(k).lower():str(v) for k,v in response.headers.items()}
                if status in (301,302,303,307,308):
                    location=headers.get("location")
                    self.c.manager.complete(current,status,headers,overrides=self.c.domain_policy)
                    if not location: raise HTTPTransportError("Redirect missing Location")
                    if hop>=self.c.max_redirects: raise HTTPTransportError("Redirect limit reached")
                    current=validate_public_url(urljoin(current,location),require_https=self.c.require_https,resolve=False); self.c.check_redirect_host(current); continue
                if status==304: return self.c.finish(original,current,status,headers,b"",method)
                body=bytearray()
                if method=="GET":
                    _validate_content_encoding(headers)
                    size=headers.get("content-length")
                    if size:
                        try:
                            if int(size)>self.c.max_bytes: raise ResponseTooLarge("Content-Length exceeds response limit")
                        except ValueError: pass
                    async for chunk in iter_chunks(response):
                        _check_deadline(deadline)
                        body.extend(chunk)
                        if len(body)>self.c.max_bytes: raise ResponseTooLarge("Response exceeds configured limit")
                _check_deadline(deadline)
                return self.c.finish(original,current,status,headers,bytes(body),method)
            except (ResponseTooLarge, UnsupportedContentEncoding) as exc:
                self.c.manager.release(current, detail=str(exc)); raise
            except (AcquisitionDeferred,HTTPStatusError,HTTPTransportError): raise
            except Exception as exc:
                self.c.fail(current,exc); raise HTTPTransportError(f"{type(exc).__name__}: {exc}") from exc
            finally:
                if response is not None: await close(response)
        raise HTTPTransportError("Redirect processing failed")
    async def __aenter__(self): return self
    async def __aexit__(self,*args): await self.close()

class AsyncHTTPXTransport(_AsyncBase):
    """Asynchronous HTTPX transport with per-request DNS-pinned connections."""
    def __init__(self, manager, *, http2=True, **opts):
        super().__init__(manager, **opts)
        self.http2 = http2
        self._closed = False
    async def _send(self, method, url, headers, target, deadline=None):
        import httpx
        deadline = deadline if deadline is not None else time.monotonic() + self.c.timeout
        transport = httpx.AsyncHTTPTransport(
            http2=self.http2, verify=True, trust_env=False,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            retries=0,
        )
        transport._pool._network_backend = _PinnedAsyncBackend(target, deadline)
        client = httpx.AsyncClient(
            transport=transport, follow_redirects=False,
            timeout=httpx.Timeout(self.c.timeout, connect=self.c.connect_timeout),
        )
        try:
            response = await client.send(
                client.build_request(method, url, headers=headers), stream=True
            )
            response._sss_client = client
            return response
        except Exception:
            await client.aclose()
            raise
    @staticmethod
    async def _chunks(response):
        async for chunk in response.aiter_raw(chunk_size=65536):
            yield chunk
    @staticmethod
    async def _close(response):
        try:
            await response.aclose()
        finally:
            await response._sss_client.aclose()
    async def get(self, url):
        if self._closed: raise RuntimeError("Transport is closed")
        return await self._fetch(url, "GET", self._send, self._chunks, self._close)
    async def head(self, url):
        if self._closed: raise RuntimeError("Transport is closed")
        return await self._fetch(url, "HEAD", self._send, self._chunks, self._close)
    async def close(self):
        self._closed = True
