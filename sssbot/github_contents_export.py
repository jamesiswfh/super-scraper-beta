"""Conflict-safe GitHub Contents API uploads for immutable run exports."""
from __future__ import annotations

import base64
import json
import time
from typing import Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def put_contents(
    api_path: str,
    content: bytes,
    *,
    headers: dict[str, str],
    branch: str = "main",
    message: str,
    opener: Callable = urlopen,
    sleeper: Callable[[float], None] = time.sleep,
    max_attempts: int = 6,
) -> str:
    """Create or replace a Contents API file, refreshing its SHA after 409s."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least one")
    encoded = base64.b64encode(content).decode("ascii")
    for attempt in range(max_attempts):
        existing_sha = None
        try:
            request = Request(api_path + "?ref=" + branch, headers=headers)
            with opener(request, timeout=30) as response:
                existing_sha = json.load(response).get("sha")
        except HTTPError as error:
            if error.code != 404:
                raise

        payload = {"message": message, "content": encoded, "branch": branch}
        if existing_sha:
            payload["sha"] = existing_sha
        request = Request(
            api_path,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="PUT",
        )
        try:
            with opener(request, timeout=90) as response:
                result = json.load(response)
            return result["commit"]["sha"]
        except HTTPError as error:
            if error.code != 409 or attempt == max_attempts - 1:
                raise
            sleeper(min(2 ** attempt, 15))
    raise RuntimeError(f"Could not export {api_path} after {max_attempts} attempts")
