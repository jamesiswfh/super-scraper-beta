"""Run-scoped JSONL observation writers shared by collector workflows."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Iterable


def rss_observation(item: dict[str, Any], *, run_id: str, run_attempt: int,
                    position: int, observed_at: str) -> dict[str, Any]:
    """Build the stable RSS observation envelope used by the RSS workflow."""
    raw_url = item.get("url")
    try:
        host = urlsplit(str(raw_url)).hostname if raw_url else None
    except ValueError:
        host = None
    identity = f"rss:{run_id}:{run_attempt}:{position}:{item.get('entry_id') or raw_url or ''}"
    return {
        "schema_version": 1,
        "event_id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        "event_type": "feed_entry_discovered",
        "discovered_by": "rss",
        "provider": "rss_atom",
        "url": raw_url,
        "title": item.get("title"),
        "publisher": host,
        "source_domain": host,
        "feed_name": item.get("feed_name"),
        "feed_url": item.get("configured_feed_url") or item.get("feed_url"),
        "final_feed_url": item.get("final_feed_url") or item.get("feed_url"),
        "entry_id": item.get("entry_id"),
        "published": item.get("published"),
        "summary": item.get("summary"),
        "observed_at": item.get("collected_at") or observed_at,
        "run_id": str(run_id),
        "run_attempt": int(run_attempt),
    }


def write_rss_observations(path: str | Path, items: Iterable[dict[str, Any]], *,
                           run_id: str, run_attempt: int,
                           observed_at: str) -> int:
    """Create one immutable observations.jsonl file; fail if it already exists."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with target.open("x", encoding="utf-8", newline="\\n") as handle:
        for count, item in enumerate(items, start=1):
            event = rss_observation(
                item, run_id=run_id, run_attempt=run_attempt,
                position=count, observed_at=observed_at,
            )
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\\n")
    return count
