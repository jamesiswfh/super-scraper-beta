# SSSBOT HTTP Engine

The HTTP engine provides two interchangeable transports for permitted web acquisition:

- `HTTPXTransport`: synchronous HTTPX with per-request DNS-pinned connections and optional HTTP/2.
- `AsyncHTTPXTransport`: asynchronous HTTPX for concurrent acquisition.

Both transports share the SSSBOT `DomainManager`, URL checks, redirect validation, response limits and conditional cache. They return an `HTTPResult`; they do not parse, classify or interpret page content.

## Safety

- HTTPS is required by default. Plain HTTP requires explicit opt-in.
- URL credentials, non-standard ports, localhost, private/reserved IPs and mixed public/private DNS answers are rejected.
- Redirects are followed manually and each destination is revalidated. Redirect hops still count against the rolling hourly request budget and cooldowns. If no explicit source interval is configured, only the engine default minimum interval is waived for the immediate redirect continuation; an explicit per-source interval remains in force.
- TLS verification is enabled; proxy environment inheritance is disabled.
- Only GET and HEAD are supported. No login or form-submission automation.
- One absolute wall-clock deadline covers DNS resolution, connection establishment, TLS negotiation, request writes, response headers, body reads and redirect hops. Each socket operation is clamped to the remaining time.
- Responses are streamed as raw bytes and limited to 10 MiB by default. Non-identity `Content-Encoding` responses are rejected rather than transparently decompressed, so compressed payloads cannot bypass the body limit.
- Every request passes through the shared Domain Manager. 429 cooldowns are honoured; 401/403 are not bypassed.
- ETag and Last-Modified validators are used for cached GET responses; 304 reuses the stored body.
- No automatic retries are performed by the transport. The Domain Manager controls cooldown/backoff.

DNS A and AAAA answers are validated before each hop and the actual TCP connection is pinned to one of those vetted addresses in both HTTPX paths. The original hostname is retained for TLS SNI, certificate verification and the HTTP Host header. Each redirect is independently resolved and pinned. Connections are not pooled across requests, avoiding reuse beyond the validated DNS decision. The HTTPX/httpcore network-backend integration uses a private HTTPX pool hook and should be covered by CI when HTTPX/httpcore are upgraded. Robots.txt and publisher terms still require separate review; public accessibility is not permission.

## Install

```bash
pip install -r requirements.txt
```

## Synchronous use

```python
from sssbot.domain_manager import DomainManager
from sssbot.http_engine import HTTPXTransport

manager = DomainManager(".sssbot_rss_state.sqlite")
with HTTPXTransport(manager, http2=True) as http:
    result = http.get("https://example.com/")
    print(result.status_code, result.url, result.text[:500])
```

## Asynchronous use

```python
from sssbot.http_engine import AsyncHTTPXTransport

async with AsyncHTTPXTransport(manager, http2=True) as http:
    result = await http.get("https://example.com/")
```

The engine creates and closes a dedicated HTTPX client for each request hop, so connections are not reused across DNS decisions. Keep the SSSBOT transport object long-lived where practical; the Domain Manager remains responsible for request budgets, cooldowns and in-flight leases.

## Defaults

| Setting | Default |
|---|---:|
| Connect timeout | 5 seconds |
| Total/read timeout | 20 seconds |
| Maximum body | 10 MiB |
| Maximum redirects | 5 |
| HTTPX connections / keep-alive | 1 / 0 per request hop |
| TLS verification | Enabled |
| Proxy environment inheritance | Disabled |

These are engineering defaults, not permission to exceed a publisher's limits. The engine is acquisition only; parsing and processing remain downstream responsibilities.
