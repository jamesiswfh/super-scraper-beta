# Super Scraper Beta

A policy-governed Python acquisition toolkit for RSS/Atom feeds, publisher web pages and structured content discovery.

This repository is the public code distribution for the SSSBOT scraper engine. It contains application code, tests and technical documentation only. Operational research, collected content, publisher state and private configuration are maintained separately.

## Status

**Beta — use in controlled, permission-aware environments.**

The project is an acquisition and observation tool. It is not a trading system and does not execute trades, manage wallets or move funds. Live trading functionality is out of scope.

## Capabilities

- RSS and Atom feed collection and validation.
- Bounded HTTP acquisition through synchronous and asynchronous HTTPX adapters.
- HTML extraction, links, headings and structured metadata.
- Brave Web Search-based publisher-domain discovery (optional).
- Same-publisher link expansion.
- SQLite-backed deduplication, queues and per-domain request governance.
- Conservative handling of redirects, response sizes, HTTP errors and publisher cooldowns.

## Quick start

Python 3.12 is the currently tested runtime.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Run the tests:

```bash
python -m unittest discover -s tests -v
```

Validate the example feed configuration:

```bash
python -m sssbot rss-validate --config feeds.example.json --limit 1
```

The example feed is disabled by default. Add only sources you are authorised to access and explicitly enable them in your own local configuration. Do not commit credentials, private source lists or operational output.

## Brave Search

Brave discovery is optional. Supply a key explicitly through the application integration that constructs `BraveSourceSearch(api_key=...)`. Do not place API keys in source files, configuration committed to Git, command-line arguments or logs.

The search adapter performs a single results-page request per discovery call; it does not paginate.

## Responsible acquisition

- Respect publisher terms, robots policies, copyright and applicable law.
- Do not bypass authentication, paywalls, access controls, rate limits or technical restrictions.
- Keep request rates conservative and honour publisher cooldowns and `Retry-After` instructions.
- Use HTTPS by default. The HTTP engine rejects local/private destinations and revalidates redirect targets.
- Review source permissions before retaining or redistributing acquired material.
- Do not assume that public availability grants a right to republish content.

The transport's technical safeguards do not replace legal, contractual or publisher-policy review.

## Hourly RSS/Atom research

The `.github/workflows/rss-hourly.yml` workflow runs from this public repository. It reads the reviewed catalogue from the private `scraper-data-beta` repository, runs a bounded RSS/Atom collection batch, and commits metadata-only results plus persistent deduplication and publisher-rotation state back to that private repository.

To enable the workflow, create a fine-grained GitHub personal access token restricted to **jamesiswfh/scraper-data-beta**, with **Contents: Read and write** permission. Add it to this repository under **Settings → Secrets and variables → Actions** as:

`BOT_DATA_REPO_TOKEN`

The token is only used to check out and write to the private data repository. Never put it in a workflow file or repository contents. The workflow runs hourly and can also be started manually with a batch size of 5 or 10 publisher domains.

The collector only uses catalogue entries previously marked `validated`; deferred and failed sources remain excluded. It retains full text supplied in RSS/Atom content fields and extracts article-page text for queued entries only when the publisher's `robots.txt` permits the SSSBOT user agent. Article-page requests are delayed across runs to respect the configured per-domain request interval, with a persistent queue for remaining articles. Extracted text, entry metadata, body provenance and fetch status are committed to the private repository under `research/rss/` and `state/`; raw HTML is not retained. Publisher terms and access restrictions still apply.

## Manual HTTP web-scraper trials

The **HTTP Web Scraper Trial** GitHub Actions workflow lets you test the migrated HTTP engine, HTML scraper and publisher-domain discovery from this public repository. It accepts a specific HTTPS URL and supports exact-URL, Brave domain-search or combined runs. The workflow runs unit tests first, applies publisher robots and request limits, and exports each report, raw capture (when produced), append-only discovery, search-result and acquisition-event ledgers plus request-governance state to the private `scraper-data-beta` repository.

Configure `BOT_DATA_REPO_TOKEN` as a fine-grained Actions secret restricted to the private data repository with Contents read/write permission. Configure `BRAVE_SEARCH_API_KEY` only if you intend to use Brave search modes. See [Manual HTTP web-scraper trial](docs/WEB-SCRAPER-TRIAL.md) for the inputs and export layout.

## Data and privacy

This public repository intentionally excludes private research archives, acquired results, publisher cooldown state, deduplication databases and production credentials. Operational outputs are exported to the private data repository with appropriate access controls and retention policies.

## Documentation

- [HTTP engine](docs/HTTP-ENGINE.md)
- [HTML scraper](docs/HTML-SCRAPER.md)
- [Source discovery](docs/SOURCE-DISCOVERY.md)
- [Crypto source access notes](docs/CRYPTO-SOURCE-ACCESS.md)

## Contributing and permissions

This repository is publicly visible for inspection. No open-source licence is granted at this stage. Unless and until a licence is added, all rights are reserved, subject to the permissions provided by GitHub's Terms of Service.

## Disclaimer

Provided for research and software development. You are responsible for ensuring that your use complies with applicable laws, publisher terms and third-party rights. No investment, trading or financial advice is provided.
