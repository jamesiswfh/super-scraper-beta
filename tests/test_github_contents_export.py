from __future__ import annotations

import base64
import json
import unittest
from io import BytesIO
from urllib.error import HTTPError

from sssbot.github_contents_export import put_contents


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class ContentsExportTests(unittest.TestCase):
    def test_conflict_refreshes_sha_and_retries_successfully(self):
        calls = []
        sleeps = []

        def opener(request, timeout):
            calls.append((request.get_method(), request.full_url, request.data, timeout))
            if request.get_method() == "GET":
                return FakeResponse({"sha": "fresh-sha"})
            if sum(1 for method, *_ in calls if method == "PUT") == 1:
                raise HTTPError(request.full_url, 409, "Conflict", {}, BytesIO(b""))
            payload = json.loads(request.data)
            self.assertEqual(payload["sha"], "fresh-sha")
            self.assertEqual(base64.b64decode(payload["content"]), b"observation")
            return FakeResponse({"commit": {"sha": "commit-ok"}})

        result = put_contents(
            "https://api.github.test/contents/run.jsonl", b"observation",
            headers={}, message="archive", opener=opener, sleeper=sleeps.append,
        )
        self.assertEqual(result, "commit-ok")
        self.assertEqual([x[0] for x in calls], ["GET", "PUT", "GET", "PUT"])
        self.assertEqual(sleeps, [1])

    def test_new_file_404_creates_without_sha(self):
        def opener(request, timeout):
            if request.get_method() == "GET":
                raise HTTPError(request.full_url, 404, "Not Found", {}, BytesIO(b""))
            payload = json.loads(request.data)
            self.assertNotIn("sha", payload)
            return FakeResponse({"commit": {"sha": "created"}})

        self.assertEqual(put_contents(
            "https://api.github.test/contents/new.jsonl", b"x",
            headers={}, message="create", opener=opener,
        ), "created")

    def test_retry_exhaustion_raises_last_conflict(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.get_method())
            if request.get_method() == "GET":
                return FakeResponse({"sha": "sha"})
            raise HTTPError(request.full_url, 409, "Conflict", {}, BytesIO(b""))

        with self.assertRaises(HTTPError) as raised:
            put_contents(
                "https://api.github.test/contents/run.jsonl", b"x",
                headers={}, message="retry", opener=opener,
                sleeper=lambda _: None, max_attempts=3,
            )
        self.assertEqual(raised.exception.code, 409)
        self.assertEqual(calls.count("PUT"), 3)
        self.assertEqual(calls.count("GET"), 3)

    def test_non_409_put_failure_is_not_retried(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.get_method())
            if request.get_method() == "GET":
                return FakeResponse({"sha": "sha"})
            raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(b""))

        with self.assertRaises(HTTPError) as raised:
            put_contents(
                "https://api.github.test/contents/run.jsonl", b"x",
                headers={}, message="forbidden", opener=opener,
                sleeper=lambda _: self.fail("must not sleep"),
            )
        self.assertEqual(raised.exception.code, 403)
        self.assertEqual(calls, ["GET", "PUT"])


if __name__ == "__main__":
    unittest.main()
