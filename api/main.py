"""Authenticated REST facade for dispatching the main SSSBOT GitHub Actions workflow."""

from __future__ import annotations

import hmac
import io
import json
import os
import uuid
import zipfile
from urllib.parse import quote, urlsplit
from functools import lru_cache
from typing import Literal
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

GITHUB_API = "https://api.github.com"
SCRAPER_OWNER = "jamesiswfh"
SCRAPER_REPO = "super-scraper-beta"
WORKFLOW_FILE = "web-scraper-trial.yml"
WORKFLOW_RUN_NAME = "HTTP Web Scraper Trial / "

app = FastAPI(
    title="SSSBOT Scraper API",
    version="0.1.0",
    description="Authenticated REST API for dispatching the main SSSBOT scraper workflow.",
)


class SettingsError(RuntimeError):
    pass


@lru_cache
def settings() -> dict[str, str]:
    required = ("SCRAPER_API_KEY", "GITHUB_TOKEN")
    values = {name: os.getenv(name, "").strip() for name in required}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SettingsError("Missing server configuration: " + ", ".join(missing))
    values["GITHUB_API_URL"] = os.getenv("GITHUB_API_URL", GITHUB_API).rstrip("/")
    values["GITHUB_OWNER"] = os.getenv("GITHUB_OWNER", SCRAPER_OWNER)
    values["GITHUB_REPO"] = os.getenv("GITHUB_REPO", SCRAPER_REPO)
    values["GITHUB_WORKFLOW"] = os.getenv("GITHUB_WORKFLOW", WORKFLOW_FILE)
    return values


async def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    try:
        expected = settings()["SCRAPER_API_KEY"]
    except SettingsError as exc:
        raise HTTPException(status_code=503, detail="API authentication is not configured") from exc
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


class ScrapeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_url: str = Field(min_length=1, max_length=2048)
    discovery_mode: Literal["exact_url", "domain_search", "both"] = "exact_url"
    keywords: str | None = Field(default=None, max_length=500)
    brave_result_count: Literal[1, 5, 10, 20] = 5
    scrape_limit: Literal[1, 2, 3] = 1
    max_depth: Literal[0, 1] = 0
    request_delay_seconds: Literal[5, 10, 15, 30] = 10

    @field_validator("source_url")
    @classmethod
    def source_url_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("source_url must not be blank")
        return value


class GitHubClient:
    def __init__(self, token: str, api_url: str = GITHUB_API):
        self.api_url = api_url
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self.client.request(method, f"{self.api_url}{path}", **kwargs)
        if response.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"GitHub API request failed ({response.status_code})",
            )
        return response

    async def dispatch(self, owner: str, repo: str, workflow: str, ref: str, inputs: dict) -> None:
        path = f"/repos/{owner}/{repo}/actions/workflows/{quote(workflow, safe='')}/dispatches"
        response = await self.request("POST", path, json={"ref": ref, "inputs": inputs})
        if response.status_code != 204:
            raise HTTPException(status_code=502, detail="GitHub did not accept the workflow dispatch")

    async def workflow_runs(self, owner: str, repo: str, workflow: str, per_page: int = 100) -> list[dict]:
        path = f"/repos/{owner}/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
        response = await self.request(
            "GET",
            path,
            params={"branch": "main", "event": "workflow_dispatch", "per_page": min(per_page, 100)},
        )
        return response.json().get("workflow_runs", [])

    async def workflow_run(self, owner: str, repo: str, run_id: int) -> dict:
        response = await self.request("GET", f"/repos/{owner}/{repo}/actions/runs/{run_id}")
        return response.json()

    async def artifact_report(self, owner: str, repo: str, run: dict) -> dict:
        run_id = int(run["id"])
        attempt = int(run.get("run_attempt") or 1)
        artifact_name = f"http-web-scraper-trial-{run_id}-attempt-{attempt}"
        response = await self.request(
            "GET",
            f"/repos/{owner}/{repo}/actions/runs/{run_id}/artifacts",
            params={"per_page": 100},
        )
        artifacts = response.json().get("artifacts", [])
        artifact = next((item for item in artifacts if item.get("name") == artifact_name), None)
        if artifact is None:
            raise HTTPException(status_code=404, detail="Workflow result artifact is not available")
        if artifact.get("expired"):
            raise HTTPException(status_code=410, detail="Workflow result artifact has expired")
        download_url = artifact.get("archive_download_url")
        if not download_url:
            raise HTTPException(status_code=502, detail="GitHub did not provide an artifact download URL")

        # Keep the GitHub token off the temporary signed download URL.
        download_response = await self.client.get(download_url, follow_redirects=False)
        if download_response.status_code == 404:
            raise HTTPException(status_code=404, detail="Workflow result artifact is not available")
        if download_response.status_code == 410:
            raise HTTPException(status_code=410, detail="Workflow result artifact has expired")
        if download_response.status_code not in (301, 302, 303, 307, 308):
            raise HTTPException(status_code=502, detail="GitHub artifact download did not redirect as expected")
        signed_url = download_response.headers.get("location")
        if not signed_url:
            raise HTTPException(status_code=502, detail="GitHub artifact download redirect is missing its location")
        archive = await self.download_signed_artifact(signed_url)
        return decode_artifact_report(archive)

    async def download_signed_artifact(self, signed_url: str) -> bytes:
        parsed = urlsplit(signed_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise HTTPException(status_code=502, detail="GitHub returned an invalid artifact download URL")

        max_bytes = 100 * 1024 * 1024
        chunks: list[bytes] = []
        total = 0
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(90.0, connect=10.0),
            follow_redirects=True,
        ) as downloader:
            async with downloader.stream("GET", signed_url) as response:
                if response.status_code >= 400:
                    raise HTTPException(status_code=502, detail="Could not download workflow result artifact")
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > max_bytes:
                            raise HTTPException(status_code=413, detail="Workflow result artifact exceeds the API download limit")
                    except ValueError:
                        pass
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise HTTPException(status_code=413, detail="Workflow result artifact exceeds the API download limit")
                    chunks.append(chunk)
        return b"".join(chunks)


async def github_client():
    try:
        cfg = settings()
    except SettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    client = GitHubClient(cfg["GITHUB_TOKEN"], cfg["GITHUB_API_URL"])
    try:
        yield client
    finally:
        await client.close()


def config() -> dict[str, str]:
    try:
        return settings()
    except SettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def find_api_run(runs: list[dict], request_id: str) -> dict | None:
    expected_title = WORKFLOW_RUN_NAME + request_id
    return next((run for run in runs if run.get("display_title") == expected_title), None)


def public_run(run: dict) -> dict:
    title = str(run.get("display_title", ""))
    job_id = title[len(WORKFLOW_RUN_NAME):] if title.startswith(WORKFLOW_RUN_NAME) else None
    return {
        "job_id": job_id,
        "run_id": run.get("id"),
        "run_number": run.get("run_number"),
        "run_attempt": run.get("run_attempt"),
        "status": run.get("status"),
        "conclusion": run.get("conclusion"),
        "created_at": run.get("created_at"),
        "updated_at": run.get("updated_at"),
        "html_url": run.get("html_url"),
        "head_branch": run.get("head_branch"),
        "display_title": run.get("display_title"),
    }


def decode_artifact_report(archive: bytes) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            reports = [
                item for item in bundle.infolist()
                if not item.is_dir() and item.filename.rsplit("/", 1)[-1] == "report.json"
            ]
            if len(reports) != 1:
                raise HTTPException(status_code=502, detail="Artifact must contain exactly one report.json")
            report_info = reports[0]
            if report_info.file_size > 25 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Scraper report exceeds the API response limit")
            raw = bundle.read(report_info)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Report root must be a JSON object")
        return payload
    except HTTPException:
        raise
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Workflow artifact report could not be decoded") from exc


@app.get("/v1/health")
async def health() -> dict:
    return {"status": "ok", "service": "sssbot-scraper-api"}


@app.get("/v1/capabilities", dependencies=[Depends(require_api_key)])
async def capabilities() -> dict:
    return {
        "workflow": WORKFLOW_FILE,
        "workflow_ref": "main",
        "discovery_modes": ["exact_url", "domain_search", "both"],
        "brave_result_counts": [1, 5, 10, 20],
        "scrape_limits": [1, 2, 3],
        "max_depths": [0, 1],
        "request_delays_seconds": [5, 10, 15, 30],
        "live_trading": False,
    }


@app.post("/v1/scrape", status_code=202, dependencies=[Depends(require_api_key)])
async def submit_scrape(payload: ScrapeRequest, gh: GitHubClient = Depends(github_client)) -> dict:
    cfg = config()
    request_id = str(uuid.uuid4())
    inputs = {
        "source_url": payload.source_url,
        "discovery_mode": payload.discovery_mode,
        "keywords": payload.keywords or "",
        "brave_result_count": str(payload.brave_result_count),
        "scrape_limit": str(payload.scrape_limit),
        "max_depth": str(payload.max_depth),
        "request_delay_seconds": str(payload.request_delay_seconds),
        "api_request_id": request_id,
    }
    await gh.dispatch(
        cfg["GITHUB_OWNER"],
        cfg["GITHUB_REPO"],
        cfg["GITHUB_WORKFLOW"],
        "main",
        inputs,
    )
    return {
        "job_id": request_id,
        "status": "queued",
        "workflow": cfg["GITHUB_WORKFLOW"],
        "workflow_ref": "main",
        "status_url": f"/v1/jobs/{request_id}",
    }


@app.get("/v1/jobs", dependencies=[Depends(require_api_key)])
async def list_jobs(limit: int = Query(default=20, ge=1, le=100), gh: GitHubClient = Depends(github_client)) -> dict:
    cfg = config()
    runs = await gh.workflow_runs(cfg["GITHUB_OWNER"], cfg["GITHUB_REPO"], cfg["GITHUB_WORKFLOW"], 100)
    api_runs = [run for run in runs if str(run.get("display_title", "")).startswith(WORKFLOW_RUN_NAME)]
    return {"jobs": [public_run(run) for run in api_runs[:limit]], "count": len(api_runs[:limit])}


@app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_api_key)])
async def get_job(job_id: uuid.UUID, gh: GitHubClient = Depends(github_client)) -> dict:
    cfg = config()
    runs = await gh.workflow_runs(cfg["GITHUB_OWNER"], cfg["GITHUB_REPO"], cfg["GITHUB_WORKFLOW"], 100)
    run = find_api_run(runs, str(job_id))
    if run is None:
        return {"job_id": str(job_id), "status": "queued", "run": None}
    return {"job_id": str(job_id), "status": run.get("status"), "run": public_run(run)}


async def load_report(run: dict, gh: GitHubClient, cfg: dict[str, str]) -> dict:
    return await gh.artifact_report(cfg["GITHUB_OWNER"], cfg["GITHUB_REPO"], run)


@app.get("/v1/jobs/{job_id}/results", dependencies=[Depends(require_api_key)])
async def get_job_results(job_id: uuid.UUID, gh: GitHubClient = Depends(github_client)) -> dict:
    cfg = config()
    runs = await gh.workflow_runs(cfg["GITHUB_OWNER"], cfg["GITHUB_REPO"], cfg["GITHUB_WORKFLOW"], 100)
    run = find_api_run(runs, str(job_id))
    if run is None:
        raise HTTPException(status_code=404, detail="Job has not appeared in GitHub Actions yet")
    if run.get("status") != "completed":
        raise HTTPException(status_code=409, detail="Scraper job has not completed")
    report = await load_report(run, gh, cfg)
    return {"job_id": str(job_id), "run": public_run(run), "report": report}


@app.get("/v1/documents/{document_id}", dependencies=[Depends(require_api_key)])
async def get_document(document_id: str, run_id: int = Query(ge=1), gh: GitHubClient = Depends(github_client)) -> dict:
    cfg = config()
    run = await gh.workflow_run(cfg["GITHUB_OWNER"], cfg["GITHUB_REPO"], run_id)
    workflow_path = run.get("path", "").split("@", 1)[0]
    if not workflow_path.endswith(WORKFLOW_FILE):
        raise HTTPException(status_code=404, detail="Run is not the scraper workflow")
    if run.get("status") != "completed":
        raise HTTPException(status_code=409, detail="Scraper job has not completed")
    report = await load_report(run, gh, cfg)
    for document in report.get("sources", {}).get("documents", []):
        if document.get("document_id") == document_id:
            return document
    raise HTTPException(status_code=404, detail="Document not found in this run's report")
