# SSSBOT HTML Scraping Engine

The HTML Scraping Engine consumes an `HTTPResult` from the existing SSSBOT HTTP Engine. It does not perform network requests, follow discovered links, authenticate, render JavaScript or bypass access controls.

## Install

```bash
pip install -r requirements.txt
```

## Basic use

```python
from sssbot.domain_manager import DomainManager
from sssbot.http_engine import HTTPXTransport
from sssbot.html_scraper import HTMLScraper

manager = DomainManager(".sssbot_rss_state.sqlite")
with HTTPXTransport(manager) as http:
    response = http.get("https://example.com/article")

scraper = HTMLScraper(raw_store="./data/raw-html")
document = scraper.scrape(response, source_id="example-research")
print(document.to_dict())
observation = document.to_observation()
```

The URL must be permitted by the publisher and the source's applicable policies. HTTP Engine controls still apply: HTTPS by default, public-destination checks, redirect validation, size/time limits, shared domain budgets and 401/403/429 handling. Direct callers of HTMLScraper remain responsible for robots.txt and publisher terms. The scheduled RSS article-body workflow separately checks and caches robots.txt before requesting linked article pages, and fails closed when robots access is denied or unavailable.

## Extraction

- Selectolax (Lexbor) parses HTML.
- lxml provides XPath traversal and tolerant fallback text extraction.
- Trafilatura extracts article-like main content after common navigation, header, footer, sidebar, form and script elements are removed; lxml provides a fallback.
- HTTPResult text decoding honours a declared response charset, with UTF-8 fallback in the HTTP Engine.
- Common Article/NewsArticle/BlogPosting JSON-LD fields fill metadata gaps.
- extruct extracts JSON-LD, Microdata, Open Graph, RDFa and Microformats.
- Link discovery records normalised HTTP(S) links and marks same-host links as internal. Discovery is observational only; no links are fetched automatically.

Missing metadata remains null. Malformed structured metadata does not discard an otherwise extractable page. Configure the byte limit with `max_html_bytes`; `max_html_chars` remains as a compatibility alias.

## Document and evidence

`ScrapedDocument` includes requested/final/canonical URLs, fetch timestamp, source ID, metadata, content, headings, links, structured data, hashes, extractor version and HTTP status.

When `raw_store` is configured, original response bytes are gzip-compressed and preserved under a SHA-256 content-addressed path. Writes use a temporary file followed by an atomic replace. The returned `raw_html_ref` is a local path; deployments must provide durable storage and backups. Without `raw_store`, the body hash is retained but the raw bytes are not persisted.

`to_observation()` produces a neutral observation envelope for later queue/BOT integration. This first implementation does not automatically enqueue or deliver observations.

## Deliberate exclusions

- No autonomous crawling or automatic link following.
- No browser automation or JavaScript rendering.
- No login, form submission, CAPTCHA handling, proxy rotation or access-control circumvention.
- No AI classification, summarisation or trading actions.
- No claim of automated robots.txt enforcement.

## Tests

```bash
python -m unittest discover -s tests -p 'test_html_scraper.py' -v
python -m unittest discover -s tests -v
```
