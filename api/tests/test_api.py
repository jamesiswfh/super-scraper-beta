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
