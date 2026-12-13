"""Adapter converting SSSBOT collector records into a neutral BOT observation envelope."""
from __future__ import annotations
from typing import Any

def to_observation(item: dict[str, Any]) -> dict[str, Any]:
    """Map RSS/Atom records to a stable, source-aware observation object."""
    return {
        "schema_version": "1.0",
        "observation_type": "web_feed_entry",
        "source": {
            "source_type": item.get("source_type", "rss_atom"),
            "name": item.get("feed_name"),
            "feed_url": item.get("feed_url"),
            "feed_title": item.get("feed_title"),
        },
        "observed_at": item.get("collected_at"),
        "published_at": item.get("published"),
        "title": item.get("title"),
        "url": item.get("url"),
        "summary": item.get("summary"),
        "author": item.get("author"),
        "tags": item.get("tags", []),
        "fingerprint": item.get("entry_id"),
        "content": item.get("content"),
        "content_fetched": item.get("content_fetched", False),
        "payload": item,
    }
