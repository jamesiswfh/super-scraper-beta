import io
import json
import os
import unittest
import zipfile
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SCRAPER_API_KEY", "test-secret")
os.environ.setdefault("GITHUB_TOKEN", "test-github-token")

from api.main import app, settings


class ScraperApiTests(unittest.TestCase):
    def setUp(self):
        settings.cache_clear()
        self.client = TestClient(app)
        self.headers = {"X-API-Key": "test-secret"}

    def tearDown(self):
        settings.cache_clear()

    def test_health_is_public(self):
        response = self.client.get("/v1/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_protected_route_rejects_missing_key(self):
        response = self.client.get("/v1/capabilities")
        self.assertEqual(response.status_code, 401)

    def test_protected_route_rejects_wrong_key(self):
        response = self.client.get("/v1/capabilities", headers={"X-API-Key": "wrong"})
        self.assertEqual(response.status_code, 401)

    def test_capabilities_requires_key_and_reports_main(self):
        response = self.client.get("/v1/capabilities", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["workflow_ref"], "main")
        self.assertFalse(response.json()["live_trading"])

    def test_scrape_rejects_unsupported_workflow_options(self):
        response = self.client.post(
            "/v1/scrape",
            headers=self.headers,
            json={"source_url": "example.com", "scrape_limit": 50},
        )
        self.assertEqual(response.status_code, 422)

    def test_scrape_dispatches_to_main_and_returns_job_id(self):
        from api.main import GitHubClient

        dispatch = AsyncMock(return_value=None)
        with patch.object(GitHubClient, "dispatch", dispatch):
            response = self.client.post(
                "/v1/scrape",
                headers=self.headers,
                json={
                    "source_url": "decrypt.co",
                    "discovery_mode": "domain_search",
                    "brave_result_count": 20,
                    "scrape_limit": 3,
                    "max_depth": 0,
                    "request_delay_seconds": 10,
                },
            )
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["workflow_ref"], "main")
        self.assertEqual(len(body["job_id"]), 36)
        dispatch.assert_awaited_once()
        args = dispatch.await_args.args
        self.assertEqual(args[3], "main")
        self.assertEqual(args[4]["api_request_id"], body["job_id"])
        self.assertEqual(args[4]["source_url"], "decrypt.co")

    def test_artifact_report_extracts_report_json(self):
        from api.main import decode_artifact_report

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("source-trials/2026-12-13/run-123-attempt-1/report.json", json.dumps({"summary": {"scraped_pages": 2}}))
            bundle.writestr("source-trials/2026-12-13/run-123-attempt-1/raw/page.html.gz", b"raw")
        self.assertEqual(decode_artifact_report(buffer.getvalue()), {"summary": {"scraped_pages": 2}})

    def test_artifact_report_rejects_missing_report(self):
        from api.main import decode_artifact_report
        from fastapi import HTTPException

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            bundle.writestr("other.txt", "not a report")
        with self.assertRaises(HTTPException) as raised:
            decode_artifact_report(buffer.getvalue())
        self.assertEqual(raised.exception.status_code, 502)

    def test_results_endpoint_reads_actions_artifact(self):
        from api.main import GitHubClient

        runs = AsyncMock(return_value=[{
            "id": 123,
            "display_title": "HTTP Web Scraper Trial / 00000000-0000-4000-8000-000000000001",
            "status": "completed",
            "run_attempt": 1,
        }])
        artifact = AsyncMock(return_value={"sources": {"documents": []}})
        with patch.object(GitHubClient, "workflow_runs", runs), patch.object(GitHubClient, "artifact_report", artifact):
            response = self.client.get(
                "/v1/jobs/00000000-0000-4000-8000-000000000001/results",
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["report"]["sources"]["documents"], [])
        artifact.assert_awaited_once()

    def test_document_endpoint_returns_conflict_until_run_completes(self):
        from api.main import GitHubClient

        run = AsyncMock(return_value={
            "path": ".github/workflows/web-scraper-trial.yml@refs/heads/main",
            "status": "in_progress",
        })
        artifact = AsyncMock()
        with patch.object(GitHubClient, "workflow_run", run), patch.object(GitHubClient, "artifact_report", artifact):
            response = self.client.get(
                "/v1/documents/doc-1?run_id=123",
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 409)
        artifact.assert_not_awaited()

    def test_artifact_report_handles_missing_and_expired_artifacts(self):
        from api.main import GitHubClient
        from fastapi import HTTPException

        client = GitHubClient("token")
        try:
            missing = AsyncMock(return_value=type("Response", (), {"json": lambda self: {"artifacts": []}})())
            with patch.object(client, "request", missing):
                with self.assertRaises(HTTPException) as raised:
                    self._run(client.artifact_report("jamesiswfh", "super-scraper-beta", {"id": 123}))
                self.assertEqual(raised.exception.status_code, 404)

            expired = AsyncMock(return_value=type("Response", (), {"json": lambda self: {"artifacts": [{
                "name": "http-web-scraper-trial-123-attempt-1", "expired": True,
            }]}})())
            with patch.object(client, "request", expired):
                with self.assertRaises(HTTPException) as raised:
                    self._run(client.artifact_report("jamesiswfh", "super-scraper-beta", {"id": 123}))
                self.assertEqual(raised.exception.status_code, 410)
        finally:
            self._run(client.close())

    def test_artifact_report_rejects_unexpected_download_response(self):
        from api.main import GitHubClient
        from fastapi import HTTPException
        import httpx

        client = GitHubClient("token")
        try:
            artifacts = {"artifacts": [{
                "name": "http-web-scraper-trial-123-attempt-1",
                "expired": False,
                "archive_download_url": "https://api.github.com/artifacts/123/zip",
            }]}
            response = type("Response", (), {"json": lambda self: artifacts})()
            with patch.object(client, "request", AsyncMock(return_value=response)), patch.object(
                client.client, "get", AsyncMock(return_value=httpx.Response(200))
            ):
                with self.assertRaises(HTTPException) as raised:
                    self._run(client.artifact_report("jamesiswfh", "super-scraper-beta", {"id": 123}))
                self.assertEqual(raised.exception.status_code, 502)
        finally:
            self._run(client.close())

    def _run(self, awaitable):
        import asyncio
        return asyncio.run(awaitable)

    def test_artifact_report_follows_signed_redirect_without_forwarding_token(self):
        from api.main import GitHubClient
        import httpx

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            bundle.writestr("report.json", json.dumps({"summary": {"scraped_pages": 1}}))
        client = GitHubClient("token")
        artifact_payload = {"artifacts": [{
            "name": "http-web-scraper-trial-123-attempt-1",
            "expired": False,
            "archive_download_url": "https://api.github.com/artifacts/123/zip",
        }]}
        api_response = type("Response", (), {"json": lambda self: artifact_payload})()
        redirect = httpx.Response(302, headers={"location": "https://signed.example/archive"})
        download = AsyncMock(return_value=redirect)
        parse_archive = AsyncMock(return_value={"summary": {"scraped_pages": 1}})
        try:
            with patch.object(client, "request", AsyncMock(return_value=api_response)), patch.object(
                client.client, "get", download
            ), patch.object(client, "download_signed_artifact", parse_archive):
                result = self._run(client.artifact_report(
                    "jamesiswfh", "super-scraper-beta", {"id": 123, "run_attempt": 1}
                ))
            self.assertEqual(result["summary"]["scraped_pages"], 1)
            self.assertEqual(download.await_args.kwargs["follow_redirects"], False)
            parse_archive.assert_awaited_once_with("https://signed.example/archive")
        finally:
            self._run(client.close())

    def test_signed_artifact_download_rejects_non_https_url(self):
        from api.main import GitHubClient
        from fastapi import HTTPException

        client = GitHubClient("token")
        try:
            with self.assertRaises(HTTPException) as raised:
                self._run(client.download_signed_artifact("http://example.com/archive"))
            self.assertEqual(raised.exception.status_code, 502)
        finally:
            self._run(client.close())

    def test_signed_artifact_download_checks_size_before_buffering(self):
        from api.main import GitHubClient
        from fastapi import HTTPException
        from unittest.mock import patch

        class FakeResponse:
            status_code = 200
            headers = {"content-length": str(101 * 1024 * 1024)}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self):
                raise AssertionError("oversized response should be rejected before reading")

        class FakeDownloader:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, *args, **kwargs):
                return FakeResponse()

        client = GitHubClient("token")
        try:
            with patch("api.main.httpx.AsyncClient", FakeDownloader):
                with self.assertRaises(HTTPException) as raised:
                    self._run(client.download_signed_artifact("https://signed.example/archive"))
            self.assertEqual(raised.exception.status_code, 413)
        finally:
            self._run(client.close())

    def test_run_matching_uses_exact_api_request_title(self):
        from api.main import find_api_run

        request_id = "00000000-0000-4000-8000-000000000001"
        runs = [
            {"display_title": "HTTP Web Scraper Trial / manual"},
            {"display_title": f"HTTP Web Scraper Trial / {request_id}", "id": 123},
        ]
        self.assertEqual(find_api_run(runs, request_id)["id"], 123)


if __name__ == "__main__":
    unittest.main()
