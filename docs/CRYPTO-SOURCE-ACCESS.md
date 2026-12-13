# Crypto research source access policy

This trial is manual-only. It does not enable production ingestion, scheduled execution, trading, or live financial actions.

## Access modes

- `rss` with `content_mode: "article"`: fetch a permitted publisher feed and then fetch the linked article only when the feed item is fresh and robots policy allows it.
- `rss` with `content_mode: "metadata_only"`: fetch and validate the publisher feed, retain only feed metadata, and never request the linked article page. A metadata-only mode does not itself grant a licence; publisher terms still apply.
- Authenticated API/MCP sources must use their documented interface and account entitlements. Do not scrape a blocked HTML page as a substitute.

## Source decisions

### The Block
Held. Its published terms say that if an RSS feed includes restricted content, it may not be shared or used in an application other than an RSS feed reader. BOT will not ingest this source until appropriate written permission or a suitable News API subscription is confirmed. Official API documentation lists News API endpoints including feed pagination and single-article lookup.

### The Defiant
The candidate feed `https://newsletter.thedefiant.io/feed` was trialled on 2026-12-08. The feed host's `robots.txt` request returned HTTP 403, so the fail-closed policy stopped before fetching the feed. It was not validated and did not reach `success_metadata_only`. The source is now held. Do not override the robots failure or retry automatically; re-enable only after an approved publisher access route is confirmed. Metadata-only mode prevents article-page fetching but does not bypass robots policy or grant a licence.

### CryptoQuant
Held pending authentication. The official CryptoQuant MCP server is `https://mcp.cryptoquant.com/mcp` and documents `recent_research`, `recent_quicktake`, `query_research`, and `query_quicktake`. The remote server uses OAuth 2.0 / PKCE and access follows the user's plan. The current trial does not implement interactive OAuth or MCP session negotiation, so it must not pretend that a normal HTML scrape is an equivalent API integration.

## 403 handling

HTTP 401/403 remains a hard stop. No proxy rotation, browser impersonation, CAPTCHA solving, access-control bypass, or automatic retry is permitted. Feed access and article access are assessed separately. A metadata-only success is counted as a successful source but is explicitly labelled `success_metadata_only`.

## Validation still required

- The Defiant requires a publisher-approved feed access route before another trial.
- The Block requires appropriate permission or a suitable News API subscription.
- CryptoQuant requires authenticated MCP/API integration.
- Santiment's feed currently fails XML parsing and needs a parser-focused investigation using a safe test fixture or publisher-approved feed response.
- Blockworks' feed returned a latest item dated 2026-01-07 in the 2026-12-08 trial, so it remains enabled for trial diagnostics but fails the 14-day freshness gate.
