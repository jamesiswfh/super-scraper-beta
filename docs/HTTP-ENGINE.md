# SSSBOT HTTP Engine

The HTTP engine provides three interchangeable transports for permitted web acquisition:

- `RequestsTransport`: synchronous jobs and compatibility.
- `HTTPXTransport`: synchronous HTTPX with connection pooling and optional HTTP/2.
- `AsyncHTTPXTransport`: asynchronous HTTPX.
- `AiohttpTransport`: asynchronous crawling with configurable connection limits.

All transports share the SSSBOT `DomainManager`, URL checks, redirect validation, response limits and conditional cache. They return an `HTTPResult`; they do not parse, classify or interpret page content.

## Safety

- HTTPS is required by default. Plain HTTP requires explicit opt-in.
- URL credentials, non-standard ports, localhost, private/reserved IPs and mixed public/private DNS answers are rejected.
- Redirects are followed manually and each destination is revalidated. Redirect hops still count against the rolling hourly request budget and cooldowns. If no explicit source interval is configured, only the engine default minimum interval is waived for the immediate redirect continuation; an explicit per-source interval remains in force.
- TLS verification is enabled; proxy environment inheritance is disabled.
- Only GET and HEAD are supported. No login or form-submission automation.
- Connect and total/read timeouts are mandatory.
- Responses are streamed and limited to 10 MiB by default.
- Every request passes through the shared Domain Manager. 429 cooldowns are honoured; 401/403 are not bypassed.
- ETag and Last-Modified validators are used for cached GET responses; 304 reuses the stored body.
- No automatic retries are performed by the transport. The Domain Manager controls cooldown/backoff.

DNS is checked before each request but is not pinned to the socket connection. DNS rebinding therefore remains a residual risk in this release. Do not expose this transport through a public API or run it against untrusted URL input until the deployment enforces destination-IP restrictions at connection time (for example, through a controlled egress proxy/firewall that blocks loopback, private, link-local, multicast and reserved ranges). Application-level DNS validation alone is not an adequate SSRF boundary. Robots.txt and publisher terms still require separate review; public accessibility is not permission.

## Install

```bash
pip install -r requirements.txt
```

## Synchronous use

```python
from sssbot.domain_manager import DomainManager
from sssbot.http_engine import HTTPXTransport, RequestsTransport

manager = DomainManager(".sssbot_rss_state.sqlite")
with HTTPXTransport(manager, http2=True) as http:
    result = http.get("https://example.com/")
    print(result.status_code, result.url, result.text[:500])

with RequestsTransport(manager) as http:
    # Use this instead of the HTTPX example above, not immediately after it:
    # the shared Domain Manager still enforces per-domain request budgets.
    result = http.get("https://another-example.net/")
```

## Asynchronous use

```python
from sssbot.http_engine import AsyncHTTPXTransport, AiohttpTransport

async with AsyncHTTPXTransport(manager, http2=True) as http:
    result = await http.get("https://example.com/")

async with AiohttpTransport(manager, max_connections=50, max_connections_per_host=2) as http:
    result = await http.get("https://example.com/")
```

Connection-pool limits do not replace Domain Manager request budgets and in-flight leases. Use one long-lived transport per worker/application lifecycle.

## Defaults

| Setting | Default |
|---|---:|
| Connect timeout | 5 seconds |
| Total/read timeout | 20 seconds |
| Maximum body | 10 MiB |
| Maximum redirects | 5 |
| HTTPX connections / keep-alive | 30 / 10 |
| aiohttp connections / per host | 50 / 2 |
| TLS verification | Enabled |
| Proxy environment inheritance | Disabled |

These are engineering defaults, not permission to exceed a publisher's limits. The engine is acquisition only; parsing and processing remain downstream responsibilities.
