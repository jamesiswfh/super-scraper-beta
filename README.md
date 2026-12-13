# Super Scraper Beta

A policy-governed Python acquisition toolkit for RSS/Atom feeds, publisher web pages and structured content discovery.

This repository is the public code distribution for the SSSBOT scraper engine. It contains application code, tests and technical documentation only. Operational research, collected content, publisher state and private configuration are maintained separately.

## Status

**Beta — use in controlled, permission-aware environments.**

The project is an acquisition and observation tool. It is not a trading system and does not execute trades, manage wallets or move funds. Live trading functionality is out of scope.

## Capabilities

- RSS and Atom feed collection and validation.
- Bounded HTTP acquisition through Requests, HTTPX and aiohttp adapters.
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

## Data and privacy

This public repository intentionally excludes private research archives, scraped content, operational reports, publisher cooldown state, link ledgers and production credentials. Store those separately with appropriate access controls and retention policies.

## Documentation

- [HTTP engine](docs/HTTP-ENGINE.md)
- [HTML scraper](docs/HTML-SCRAPER.md)
- [Source discovery](docs/SOURCE-DISCOVERY.md)
- [Crypto source access notes](docs/CRYPTO-SOURCE-ACCESS.md)

## Contributing and permissions

This repository is publicly visible for inspection. No open-source licence is granted at this stage. Unless and until a licence is added, all rights are reserved, subject to the permissions provided by GitHub's Terms of Service.

## Disclaimer

Provided for research and software development. You are responsible for ensuring that your use complies with applicable laws, publisher terms and third-party rights. No investment, trading or financial advice is provided.
