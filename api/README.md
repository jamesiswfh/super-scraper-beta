# SSSBOT Scraper REST API

A thin, authenticated REST facade over the existing GitHub Actions scraper workflow. It does not run a second scraper engine.

## Behaviour

- API code is developed/deployed from `ws-dev`.
- Scraping is always dispatched against `main` in `jamesiswfh/super-scraper-beta`.
- The API accepts only the inputs supported by `web-scraper-trial.yml`.
- GitHub Actions performs acquisition, request governance, extraction, provenance and export.
- The API reads completed reports from the private `jamesiswfh/scraper-data-beta` repository.
- No live trading functionality is exposed.

## Render deployment

Create a Render **Web Service** using this repository:

- Branch: `ws-dev`
- Root directory: repository root
- Runtime: Python
- Build command: `pip install -r api/requirements.txt`
- Start command: `uvicorn api.main:app --host 0.0.0.0 --port $PORT`
- Health check path: `/v1/health`

Set these environment variables in Render (never commit their values):

| Variable | Purpose |
|---|---|
| `SCRAPER_API_KEY` | High-entropy secret shared with authorised API clients |
| `GITHUB_TOKEN` | Fine-grained token for `super-scraper-beta`; Actions read/write permission to dispatch and read workflow runs |
| `DATA_REPO_TOKEN` | Separate fine-grained token for `scraper-data-beta`; Contents read-only |
| `GITHUB_OWNER` | `jamesiswfh` |
| `GITHUB_REPO` | `super-scraper-beta` |
| `GITHUB_WORKFLOW` | `web-scraper-trial.yml` |
| `GITHUB_REF` | `main` (the API deliberately dispatches main) |
| `DATA_REPO` | `scraper-data-beta` |

Generate `SCRAPER_API_KEY` outside the repository, for example with `openssl rand -hex 32`. Put it in Render's environment settings and in the authorised client's secret store. Do not put it in a URL, source file, GitHub workflow input or log.

The GitHub token must be able to dispatch the workflow in the public scraper repository. The data token is separate and should be read-only, scoped only to the private data repository. The workflow itself continues to use its existing Actions secrets `BOT_DATA_REPO_TOKEN` and `BRAVE_SEARCH_API_KEY`; the REST API never receives or returns those secrets.

## Authentication

All routes except `GET /v1/health` require:

```http
X-API-Key: <SCRAPER_API_KEY>
```

Invalid or missing keys receive HTTP 401. Missing server-side configuration receives HTTP 503.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/health` | Public health check |
| GET | `/v1/capabilities` | Supported workflow options |
| POST | `/v1/scrape` | Dispatch a scraper run on main |
| GET | `/v1/jobs` | List recent API-dispatched workflow runs |
| GET | `/v1/jobs/{job_id}` | Resolve API job ID to GitHub run/status |
| GET | `/v1/jobs/{job_id}/results` | Retrieve the completed report from private data storage |
| GET | `/v1/documents/{document_id}?run_id={run_id}` | Retrieve one document from a run report |

### Submit a job

`POST /v1/scrape`

```json
{
  "source_url": "decrypt.co",
  "discovery_mode": "domain_search",
  "keywords": "",
  "brave_result_count": 20,
  "scrape_limit": 3,
  "max_depth": 0,
  "request_delay_seconds": 10
}
```

The API returns HTTP 202 and an opaque UUID job ID. GitHub Actions dispatch is asynchronous; use the returned status URL to check progress.

### Example client request

```bash
curl -X POST "$SCRAPER_API_URL/v1/scrape" \
  -H "X-API-Key: $SCRAPER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"source_url":"decrypt.co","discovery_mode":"domain_search","brave_result_count":20,"scrape_limit":3,"max_depth":0,"request_delay_seconds":10}'
```

## Workflow correlation requirement

The production workflow on `main` must define the optional `api_request_id` workflow_dispatch input and use it in its `run-name`. This lets the API reliably map its UUID to the correct GitHub Actions run without guessing based on timestamps or confusing API jobs with manual runs. The input is correlation metadata only and does not change scraper behaviour.

## Local development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r api/requirements.txt
export SCRAPER_API_KEY="$(openssl rand -hex 32)"
export GITHUB_TOKEN="..."
export DATA_REPO_TOKEN="..."
uvicorn api.main:app --reload
```

Interactive OpenAPI docs are available at `/docs` when running locally or on the Render service. Protect the service with its API key; do not expose credentials in screenshots or shared docs.

## Operational notes

- The API has no local job database; job-to-run correlation is carried by the workflow run name and can survive API restarts.
- `GET /v1/jobs` lists recent workflow-dispatch runs whose display title uses the API prefix.
- Results are read from the existing private report export path. A report may not be available until the workflow export step has completed.
- The API does not bypass robots rules, publisher cooldowns, request limits or other scraper governance.
- The API's `GITHUB_TOKEN` and `DATA_REPO_TOKEN` are never sent to clients.
