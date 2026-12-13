"""Safe, policy-governed HTTP transports for SSSBOT."""
from __future__ import annotations
import ipaddress, re, socket
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlsplit, urlunsplit
from .domain_manager import AcquisitionDeferred, DomainManager, retry_after_seconds

class HTTPTransportError(RuntimeError): pass
class UnsafeURL(HTTPTransportError): pass
class ResponseTooLarge(HTTPTransportError): pass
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

def validate_public_url(url: str, *, require_https: bool = True) -> str:
    if not isinstance(url, str) or len(url) > 2048: raise UnsafeURL("Invalid or oversized URL")
    try:
        parsed = urlsplit(url); port = parsed.port
    except ValueError as exc: raise UnsafeURL(f"Malformed URL: {exc}") from exc
    schemes = {"https"} if require_https else {"https", "http"}
    if parsed.scheme.lower() not in schemes: raise UnsafeURL("URL scheme is not permitted")
    if not parsed.hostname or parsed.username or parsed.password: raise UnsafeURL("Hostname required; URL credentials forbidden")
    if port not in (None, 80, 443): raise UnsafeURL("Non-standard ports are blocked")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"): raise UnsafeURL("Local hostnames are blocked")
    try: addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            records = socket.getaddrinfo(host, port or (443 if parsed.scheme.lower()=="https" else 80), type=socket.SOCK_STREAM)
            addresses = {ipaddress.ip_address(record[4][0]) for record in records}
        except OSError as exc: raise UnsafeURL(f"Hostname resolution failed: {exc}") from exc
    if not addresses or any(not ip.is_global for ip in addresses): raise UnsafeURL("Non-public or reserved destination rejected")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path or "/", parsed.query, ""))

class _Controller:
    def __init__(self, manager: DomainManager, *, timeout=20.0, connect_timeout=5.0,
                 max_bytes=10*1024*1024, max_redirects=5, require_https=True,
                 domain_policy=None, allowed_redirect_hosts=None, user_agent="SSSBOT/1.0 (+https://github.com/jamesiswfh/super-scraper-beta; responsible research acquisition)"):
        if timeout <= 0 or connect_timeout <= 0 or max_bytes < 1 or max_redirects < 0: raise ValueError("Invalid HTTP engine limits")
        self.manager, self.timeout, self.connect_timeout = manager, timeout, connect_timeout
        self.max_bytes, self.max_redirects, self.require_https = max_bytes, max_redirects, require_https
        self.domain_policy, self.user_agent = domain_policy, user_agent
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
    def reserve(self, url, *, redirect=False):
        validate_public_url(url, require_https=self.require_https)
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
            if reason == "hourly request budget exhausted":
                reason_code = "hourly_request_budget"
            elif reason.startswith("cooldown active"):
                reason_code = "domain_cooldown"
            elif reason == "another request is already in flight":
                reason_code = "request_in_flight"
            elif reason.startswith("domain status is "):
                reason_code = "domain_status"
            else:
                reason_code = "request_policy"
            raise AcquisitionDeferred(
                f"{domain}: {reason}", domain=domain,
                cooldown_source=reason_code, deferral_reason=reason,
            )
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

class _SyncBase:
    def __init__(self, manager, **opts): self.c = _Controller(manager, **opts)
    def _fetch(self,url,method,send,iter_chunks,close):
        if method not in ("GET","HEAD"): raise ValueError("Only GET and HEAD are supported")
        original = validate_public_url(url,require_https=self.c.require_https); current=original
        for hop in range(self.c.max_redirects+1):
            self.c.reserve(current, redirect=hop > 0); response=None
            try:
                response=send(method,current,self.c.headers(original,method))
                status=int(response.status_code); headers={str(k).lower():str(v) for k,v in response.headers.items()}
                if status in (301,302,303,307,308):
                    location=headers.get("location")
                    self.c.manager.complete(current,status,headers,overrides=self.c.domain_policy)
                    if not location: raise HTTPTransportError("Redirect missing Location")
                    if hop >= self.c.max_redirects: raise HTTPTransportError("Redirect limit reached")
                    current=validate_public_url(urljoin(current,location),require_https=self.c.require_https); self.c.check_redirect_host(current); continue
                if status == 304: return self.c.finish(original,current,status,headers,b"",method)
                body=bytearray()
                if method=="GET":
                    size=headers.get("content-length")
                    if size:
                        try:
                            if int(size)>self.c.max_bytes: raise ResponseTooLarge("Content-Length exceeds response limit")
                        except ValueError: pass
                    for chunk in iter_chunks(response):
                        body.extend(chunk)
                        if len(body)>self.c.max_bytes: raise ResponseTooLarge("Response exceeds configured limit")
                return self.c.finish(original,current,status,headers,bytes(body),method)
            except ResponseTooLarge as exc:
                self.c.manager.release(current, detail=str(exc)); raise
            except (AcquisitionDeferred,HTTPStatusError,HTTPTransportError): raise
            except Exception as exc:
                self.c.fail(current,exc); raise HTTPTransportError(f"{type(exc).__name__}: {exc}") from exc
            finally:
                if response is not None: close(response)
        raise HTTPTransportError("Redirect processing failed")
    def __enter__(self): return self
    def __exit__(self,*args): self.close()

class RequestsTransport(_SyncBase):
    """Synchronous Requests adapter for simple jobs and compatibility."""
    def __init__(self,manager,**opts):
        super().__init__(manager,**opts)
        import requests
        self.session=requests.Session(); self.session.trust_env=False; self.session.verify=True
    def _send(self,method,url,headers):
        return self.session.request(method,url,headers=headers,timeout=(self.c.connect_timeout,self.c.timeout),allow_redirects=False,stream=True)
    @staticmethod
    def _chunks(r): return r.iter_content(chunk_size=65536)
    @staticmethod
    def _close(r): r.close()
    def get(self,url): return self._fetch(url,"GET",self._send,self._chunks,self._close)
    def head(self,url): return self._fetch(url,"HEAD",self._send,self._chunks,self._close)
    def close(self): self.session.close()

class HTTPXTransport(_SyncBase):
    """Synchronous HTTPX adapter with connection pooling and optional HTTP/2."""
    def __init__(self,manager,*,http2=True,**opts):
        super().__init__(manager,**opts)
        import httpx
        self.client=httpx.Client(http2=http2,verify=True,trust_env=False,follow_redirects=False,
            timeout=httpx.Timeout(self.c.timeout,connect=self.c.connect_timeout),
            limits=httpx.Limits(max_connections=30,max_keepalive_connections=10))
    def _send(self,method,url,headers):
        return self.client.send(self.client.build_request(method,url,headers=headers),stream=True)
    @staticmethod
    def _chunks(r): return r.iter_bytes(chunk_size=65536)
    @staticmethod
    def _close(r): r.close()
    def get(self,url): return self._fetch(url,"GET",self._send,self._chunks,self._close)
    def head(self,url): return self._fetch(url,"HEAD",self._send,self._chunks,self._close)
    def close(self): self.client.close()

class _AsyncBase:
    def __init__(self,manager,**opts): self.c=_Controller(manager,**opts)
    async def _fetch(self,url,method,send,iter_chunks,close):
        if method not in ("GET","HEAD"): raise ValueError("Only GET and HEAD are supported")
        original=validate_public_url(url,require_https=self.c.require_https); current=original
        for hop in range(self.c.max_redirects+1):
            self.c.reserve(current, redirect=hop > 0); response=None
            try:
                response=await send(method,current,self.c.headers(original,method))
                status=int(response.status); headers={str(k).lower():str(v) for k,v in response.headers.items()}
                if status in (301,302,303,307,308):
                    location=headers.get("location")
                    self.c.manager.complete(current,status,headers,overrides=self.c.domain_policy)
                    if not location: raise HTTPTransportError("Redirect missing Location")
                    if hop>=self.c.max_redirects: raise HTTPTransportError("Redirect limit reached")
                    current=validate_public_url(urljoin(current,location),require_https=self.c.require_https); self.c.check_redirect_host(current); continue
                if status==304: return self.c.finish(original,current,status,headers,b"",method)
                body=bytearray()
                if method=="GET":
                    size=headers.get("content-length")
                    if size:
                        try:
                            if int(size)>self.c.max_bytes: raise ResponseTooLarge("Content-Length exceeds response limit")
                        except ValueError: pass
                    async for chunk in iter_chunks(response):
                        body.extend(chunk)
                        if len(body)>self.c.max_bytes: raise ResponseTooLarge("Response exceeds configured limit")
                return self.c.finish(original,current,status,headers,bytes(body),method)
            except ResponseTooLarge as exc:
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
    """Asynchronous HTTPX adapter."""
    def __init__(self,manager,*,http2=True,**opts):
        super().__init__(manager,**opts)
        import httpx
        self.client=httpx.AsyncClient(http2=http2,verify=True,trust_env=False,follow_redirects=False,
            timeout=httpx.Timeout(self.c.timeout,connect=self.c.connect_timeout),
            limits=httpx.Limits(max_connections=30,max_keepalive_connections=10))
    async def _send(self,method,url,headers):
        return await self.client.send(self.client.build_request(method,url,headers=headers),stream=True)
    @staticmethod
    async def _chunks(r):
        async for chunk in r.aiter_bytes(chunk_size=65536): yield chunk
    @staticmethod
    async def _close(r): await r.aclose()
    async def get(self,url): return await self._fetch(url,"GET",self._send,self._chunks,self._close)
    async def head(self,url): return await self._fetch(url,"HEAD",self._send,self._chunks,self._close)
    async def close(self): await self.client.aclose()

class AiohttpTransport(_AsyncBase):
    """aiohttp adapter with explicit total and per-host connection limits."""
    def __init__(self,manager,*,max_connections=50,max_connections_per_host=2,**opts):
        super().__init__(manager,**opts)
        if max_connections<1 or max_connections_per_host<1: raise ValueError("Connection limits must be positive")
        import aiohttp
        self.aiohttp=aiohttp
        self.connector=aiohttp.TCPConnector(limit=max_connections,limit_per_host=max_connections_per_host,ssl=True)
        self.timeout=aiohttp.ClientTimeout(total=self.c.timeout,connect=self.c.connect_timeout,sock_read=self.c.timeout)
        self.session=None
    async def __aenter__(self):
        self.session=self.aiohttp.ClientSession(connector=self.connector,timeout=self.timeout,trust_env=False,auto_decompress=False)
        return self
    async def _send(self,method,url,headers):
        if self.session is None: raise RuntimeError("Use AiohttpTransport inside async with")
        return await self.session.request(method,url,headers=headers,allow_redirects=False,ssl=True)
    @staticmethod
    async def _chunks(r):
        async for chunk in r.content.iter_chunked(65536): yield chunk
    @staticmethod
    async def _close(r): r.release()
    async def get(self,url): return await self._fetch(url,"GET",self._send,self._chunks,self._close)
    async def head(self,url): return await self._fetch(url,"HEAD",self._send,self._chunks,self._close)
    async def close(self):
        if self.session is not None:
            await self.session.close(); self.session=None
        else: await self.connector.close()
