# Source-domain link discovery

The source discovery capability finds indexed pages belonging to a supplied
website, then expands the result set by extracting links from scraped pages.

## Behaviour

- `source_domain` is required and must be a hostname (for example
  `coindesk.com`), not a URL.
- A manually supplied HTTPS `seed_urls` list can be used without Brave
  (`use_brave=False`), with Brave (`use_brave=True`), or alongside it.
  Manual URLs must belong to the selected publisher domain or a subdomain.
- An optional `url_allowed` callback can enforce robots policy before each
  page fetch; denied URLs are recorded and are not fetched.
- `keywords` are optional. Brave receives a publisher-scoped query targeting
  cryptocurrency, blockchain and Web3 news/research/analysis, with negative
  terms for common navigation pages; supplied keywords are appended.
- Brave results are accepted only when they are HTTPS URLs on the exact source
  domain or one of its subdomains. Obvious navigation/listing routes (about,
  team, contact, search, categories, tags, topics, login and similar pages) are
  filtered before they consume the page-fetch budget.
- The existing SSSBOT HTTP transport performs all page retrieval. This retains
  HTTPS enforcement, public-address validation, redirect controls, response
  limits, caching and DomainManager request governance.
- HTMLScraper extracts links. Only same-domain/subdomain links are recursively
  scraped; external links are returned as references and are not followed.
- ``scrape_limit` bounds total page fetches and `max_depth` bounds expansion.
  Depth 0 scrapes only Brave seeds; depth 1 additionally scrapes links found
  on those seeds.
- URLs are deduplicated, fragments removed, and each result records whether it
  came from Brave or a parent page, plus its parent URL.


## Temporary domain-scoped URL blacklist

Rejected Brave results classified as obvious navigation/listing pages are retained
in the append-only discovery ledger and used as a temporary URL blacklist. Entries
are keyed by canonical HTTPS URL and grouped by their hostname, so a rejected path
on one publisher does not block the same path on another publisher and does not
disable the publisher domain as a whole.

Only `navigation_candidate` rejections are blacklisted. Off-domain results,
duplicates, invalid URLs, robots denials, HTTP 403/429 responses, timeouts and
server errors are not classified as useless content. Explicit manual seed URLs
remain usable. Active entries suppress matching Brave results, queued candidates
and recursively extracted links.

The default review interval is 30 days from the most recent rejection. After that
period an entry becomes `review_due` and stops suppressing discovery, allowing it
to be reconsidered. Trial reports include the entries, domain, occurrence count,
last-seen time and review date. This is an expiry-based review mechanism, not an
automatic judgement that a publisher or entire domain is permanently bad. The
ledger remains append-only; no prior discovery events are deleted or rewritten.

The read-only `crypto_source_preflight.py` report reads this same ledger and
surfaces blacklist health, active URL counts by domain, the review interval,
and the full list of review-due URLs (including last-seen time and rejection
count). A malformed or unreadable ledger is reported as a blacklist error
rather than silently shown as an empty blacklist. This preflight performs no
network requests and does not write either the ledger or publisher
cooldown/budget state.

## RSS and Atom feed handling

The scraper recognises RSS and Atom media types (`application/rss+xml`, `application/atom+xml`)
and XML feed media types (`application/xml`, `text/xml`, and `application/rdf+xml`). XML is
accepted only when feedparser identifies it as an RSS or Atom feed; arbitrary XML documents
remain unsupported.

Feed entries are converted into same-domain discovery candidates using their alternate article
links, titles and summaries. Feed URLs are reported separately in `feed_urls`; `scraped_pages`
contains article pages, not feed documents. One feed is parsed per publisher discovery run,
and feed entries are prioritised ahead of unrelated search results. The configured `scrape_limit`
applies to article pages, so a limit of 1 can parse the selected RSS feed and then fetch one
permitted article. Feed and article requests still pass through the existing robots check and
SSSBOT HTTP transport; off-domain entries are never fetched.

## Example

```python
from sssbot.domain_manager import DomainManager
from sssbot.http_engine import RequestsTransport
from sssbot.html_scraper import HTMLScraper
from sssbot.source_discovery import BraveSourceSearch, SourceDiscovery

manager = DomainManager(".sssbot/domains.sqlite")
with RequestsTransport(manager) as transport:
    import os

    discovery = SourceDiscovery(
        BraveSourceSearch(os.environ["BRAVE_SEARCH_API_KEY"]),
        transport,
        HTMLScraper(),
    )
    report = discovery.discover(
        "coindesk.com",
        keywords=None,       # optional
        search_count=20,
        scrape_limit=10,
        max_depth=1,
    )
    print(report.to_dict())
```

Supply `BRAVE_SEARCH_API_KEY` explicitly to `BraveSourceSearch`; the example
reads it from the environment and passes it to the constructor. The adapter
does not read ambient environment variables itself. Brave Search API requests
are not made by tests. HTTP 401 and 403 responses are surfaced; HTTP 429 responses honour the
publisher's `Retry-After` header (delta-seconds or HTTP date) or the configured
domain backoff when the header is absent or invalid. A 429 is recorded as a
deferred acquisition with structured cooldown diagnostics in the discovery
report. The request is not retried in the same run, and no access-control
bypass is attempted.

This module discovers links only. It does not write research records, schedule
jobs, or invoke any trading functionality.


## GitHub Actions manual URL trial

The **Crypto Research Source Trial** workflow on `http-dev` now accepts a
configured publisher selection or a custom HTTPS page URL. Its discovery mode
can be `exact_url` (fetch only the supplied page as the seed), `domain_search`
(search Brave within the URL's publisher domain), or `both` (combine the
manual page and Brave results).

Brave is called at most once per workflow run. The request asks for 1-20
results (default 20); the adapter does not send an offset or paginate, so the
response is limited to one results page. Exact-URL-only mode does not require
the Brave API key. Domain-search and both modes require the
`BRAVE_SEARCH_API_KEY` repository Actions secret.

All seed and expanded pages pass through the existing SSSBOT HTTP transport and
a fail-closed robots check. Only HTTPS URLs on the selected publisher domain
or its subdomains are fetched. External references are recorded but not
followed. The workflow remains manually confirmed and production-disabled.


## Cross-run publisher cooldown persistence

The manual GitHub Actions trial persists publisher request-governance state in
`research/crypto/publisher-cooldowns.json`. Version 2 stores active temporary
cooldowns and the minimal per-domain timestamps needed for the rolling hourly
request budget and minimum request interval. Request-budget records contain only
the publisher hostname, last-request timestamp and timestamps of request starts
within the preceding hour. They contain no request URLs, outcomes, headers,
cookies, response bodies or raw HTML.

At the start of a run, unexpired cooldowns are restored into the request gate before
any publisher request can be made. Expired entries are ignored. Invalid or
unsupported state is rejected before acquisition (fail closed). At the end of a
run, the workflow commits the updated state alongside the immutable trial report.
The workflow concurrency group serialises manual trial runs on the same ref.

This makes temporary 429 and 5xx cooldowns, rolling hourly request counts and
minimum inter-request intervals survive fresh GitHub-hosted runners. Version 1
cooldown files are accepted and upgraded to version 2 on the next completed run.
Expired hourly timestamps are ignored, duplicate timestamps are not counted twice,
and restored timestamps are merged conservatively with local state. Malformed or
unsupported state fails closed before acquisition. Other SQLite state (including
response cache and detailed event diagnostics) remains runner-local. No automatic
retry is added, and publisher restrictions are never bypassed.


## GitHub Actions deferred trial outcomes

When no page is scraped, a source trial is reported as `overall_status=deferred`
when publisher request deferral explains every acquisition blocker. This includes
structured transport deferrals and robots checks recorded as `robots_deferred`;
the generic `robots_policy_denied` discovery error is correlated with its robots
audit entry so an hourly-budget deferral is not misclassified as a hard failure.
If an unrelated discovery, configuration, robots-policy or acquisition error is
also present, the source remains `failed` rather than allowing a deferral to mask
that error.

A deferred outcome is a completed, policy-compliant result rather than an
execution failure: the script exits successfully and emits a GitHub Actions
warning annotation. The job summary explains that acquisition was deferred and
no retry was attempted. A genuine `overall_status=failed` continues to exit
non-zero and fail the job; a successful scrape remains a normal successful
outcome. Always inspect the report summary and source-level status rather than
treating a green job alone as proof that pages were acquired.

## All-publisher read-only preflight

When the manual workflow publisher selection is **All**, the wrapper reads the
persisted metadata-only publisher state before invoking the single-publisher
runner. It checks the configured seed hostname against its active cooldown,
rolling 60-minute request-start timestamps, and configured minimum request
interval. State is reloaded before each publisher because an earlier publisher
run may have updated the shared state file.

A publisher blocked by a known cooldown or exhausted hourly budget is recorded
as `deferred` with its request count, remaining budget and estimated next
eligible time. It is not passed to the single-publisher runner: no Brave Search
call, robots request or publisher HTTP request is made for that publisher.
Other publishers can still proceed. Held publishers remain untouched.

Preflight is read-only; it does not reserve request slots, change cooldowns,
or reset budgets. If the persisted state is malformed or unsupported, the
publisher is not contacted and the report records a failure. The combined
report distinguishes publishers attempted from publishers skipped by preflight.
This is an optimisation and an early gate, not a guarantee that a publisher
will remain available: the normal transport, robots policy and request gate
remain authoritative for every request after preflight.


## Manual Preflight Only workflow option

The manual workflow's **Preflight Only** selection reads the persisted
metadata-only publisher state and reports readiness for every enabled publisher.
It reports `ready`, `deferred`, or `failed` for enabled publishers and retains
the configured `held` publishers in the report without checking them.

The check uses each publisher's configured seed hostname, rolling 60-minute
request-start timestamps, active cooldown and configured minimum request
interval. For configured RSS publishers (and custom URLs that look like feed endpoints)
it also checks that enough request budget remains for robots.txt, one feed
fetch and the configured article sample count, regardless of discovery mode.
This reserves capacity if domain search happens to return a feed URL.
It reports the request count, remaining budget, minimum request plan, active
cooldown and estimated next eligible time where applicable. It does not invoke the
single-publisher scraper, call Brave Search, fetch robots.txt, or contact a
publisher. It makes no request-budget reservations and does not write or stage
`publisher-cooldowns.json`; only the read-only preflight report is saved to
research history.

If the persisted publisher-state file is missing, the command stops rather than
reporting publishers as ready. Malformed per-publisher state is reported as a
preflight failure, and that publisher is not contacted. A green workflow means
the readiness report was produced successfully, not that any publisher was
scraped. The report's `publishers_attempted`, `network_requests_made` and
`brave_search_calls_made` values remain zero.


## Publisher trial request-budget preflight

The All runner now requires enough remaining publisher-host request budget for
the minimum acquisition plan before starting a feed-backed trial. For an RSS publisher with one article, that plan reserves one robots.txt
request, one feed fetch and one article fetch. If fewer than three requests remain,
the publisher is deferred before Brave Search, robots or publisher requests;
the unused budget is preserved. The single-publisher runner applies the same
read-only check. Larger scrape limits increase the minimum required budget.
This avoids starting a feed request only to exhaust the hourly allowance before
the article fetch. The request gate remains authoritative for every actual
request, including redirects.
