# Manual HTTP web-scraper trial

The **HTTP Web Scraper Trial** workflow runs from this public repository and uses the migrated SSSBOT HTTP engine, HTML scraper and source-discovery module.

## Start a trial

1. Open **Actions → HTTP Web Scraper Trial → Run workflow** in `jamesiswfh/super-scraper-beta`.
2. Enter a hostname or page URL, with or without `https://` (for example, `blog.kraken.com` or `blog.kraken.com/crypto-education/article`). HTTPS is added automatically when omitted. Its hostname becomes the publisher boundary.
3. Choose:
   - `exact_url`: fetch the supplied URL only as the seed.
   - `domain_search`: search Brave within the supplied URL's publisher domain.
   - `both`: use the supplied URL and one Brave results page.
4. Choose the result count, page-fetch limit, same-domain expansion depth and request delay.
5. Start the workflow and inspect the Actions summary and artifact.

The workflow runs the repository unit tests before making publisher requests. The scraper validates public HTTPS destinations, limits redirects to the selected publisher, checks `robots.txt`, applies the persisted per-domain request gate and does not retry around publisher restrictions. When the scraper's own minimum-interval gate temporarily defers a request, the trial runner waits for that interval and retries once; publisher `Retry-After`, hourly-budget, in-flight and access-restriction deferrals are never automatically retried. Only one Brave results page is requested per run. Exact-URL mode does not need a Brave key.

## Required Actions secrets

Configure these in **Settings → Secrets and variables → Actions** on the public repository:

- `BOT_DATA_REPO_TOKEN`: fine-grained token restricted to `jamesiswfh/scraper-data-beta`, with **Contents: Read and write**.
- `BRAVE_SEARCH_API_KEY`: required only for `domain_search` and `both`.

The private-repository token is used only by the export step. Never put either credential in repository files or workflow inputs.

## Private exports

Every completed trial exports its report and any compressed raw captures to:

- `research/crypto/source-trials/YYYY-MM-DD/run-RUN_ID-attempt-N/`
- `research/crypto/archive/raw/RUN_ID-attempt-N/`

Shared discovery history and request-governance state are persisted at:

- `research/crypto/discovered-links.jsonl` (append-only URL discovery events)
- `research/crypto/search-results.jsonl` (every Brave result, accepted and rejected, with query and decision provenance)
- `research/crypto/acquisition-events.jsonl` (successful, failed, blocked and deferred acquisition attempts)
- `state/crypto/sssbot_domains.sqlite` (per-publisher request/cooldown state)

The three JSONL ledgers are append-only and de-duplicate identical event IDs on re-runs. Search-result and acquisition records contain metadata only: canonicalised URLs, titles/snippets, decisions, statuses and provenance. They do not store API credentials, response headers or raw page bodies. Raw HTML remains in the separately controlled archive when enabled.

The workflow is manually triggered only. It does not schedule autonomous crawling, invoke trading, connect wallets or execute financial actions. A green run should be checked alongside the report's `summary.overall_status`; a deferred result means publisher policy or request governance prevented acquisition.
