"""Durable SQLite observation queue for SSSBOT to BOT delivery."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path).expanduser()
    if p.parent != Path("."):
        p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p), timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA busy_timeout=30000")
    return db


@contextmanager
def _connection(path: str | Path):
    """Connection context that commits/rolls back and always closes the handle."""
    db = _connect(path)
    try:
        with db:
            yield db
    finally:
        db.close()


def _init(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS observation_queue (
            observation_id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','processing','processed','dead_letter')),
            attempts INTEGER NOT NULL DEFAULT 0,
            available_at REAL NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            locked_at REAL,
            worker_id TEXT,
            claim_token TEXT,
            last_error TEXT
        )
    """)
    # Upgrade databases created before claim fencing was introduced.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(observation_queue)")}
    if "claim_token" not in columns:
        db.execute("ALTER TABLE observation_queue ADD COLUMN claim_token TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_observation_queue_ready ON observation_queue(status, available_at)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS queue_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            detail TEXT
        )
    """)


def _identity(payload: dict[str, Any]) -> str:
    fingerprint = payload.get("fingerprint")
    if fingerprint:
        return str(fingerprint)
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def enqueue_with_status(path: str | Path, payload: dict[str, Any]) -> tuple[str, bool]:
    """Persist idempotently and report whether a new queue row was inserted."""
    fingerprint = _identity(payload)
    observation_id = hashlib.sha256(fingerprint.encode()).hexdigest()
    now = utc_now()
    with _connection(path) as db:
        _init(db)
        cursor = db.execute(
            "INSERT OR IGNORE INTO observation_queue(observation_id,fingerprint,payload_json,status,attempts,available_at,created_at,updated_at) VALUES(?,?,?,'pending',0,?,?,?)",
            (observation_id, fingerprint, json.dumps(payload, ensure_ascii=False), time.time(), now, now),
        )
        inserted = cursor.rowcount == 1
        if inserted:
            db.execute(
                "INSERT INTO queue_events(observation_id,event_type,created_at) VALUES(?,?,?)",
                (observation_id, "enqueued", now),
            )
        else:
            row = db.execute(
                "SELECT observation_id FROM observation_queue WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
            if row is None:
                raise RuntimeError("Queue insert was ignored but the existing fingerprint could not be found")
            observation_id = str(row["observation_id"])
    return observation_id, inserted


def enqueue(path: str | Path, payload: dict[str, Any]) -> str:
    """Persist payload idempotently; return observation ID (existing or new)."""
    observation_id, _inserted = enqueue_with_status(path, payload)
    return observation_id


def claim(path: str | Path, *, worker_id: str = "worker", limit: int = 1) -> list[dict[str, Any]]:
    """Atomically claim due items; each claim receives a unique fencing token."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    now_epoch, now = time.time(), utc_now()
    claimed: list[dict[str, Any]] = []
    with _connection(path) as db:
        _init(db)
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT observation_id,payload_json,attempts FROM observation_queue WHERE status='pending' AND available_at<=? ORDER BY created_at LIMIT ?",
            (now_epoch, limit),
        ).fetchall()
        for row in rows:
            token = uuid.uuid4().hex
            cursor = db.execute(
                "UPDATE observation_queue SET status='processing',attempts=attempts+1,locked_at=?,worker_id=?,claim_token=?,updated_at=? WHERE observation_id=? AND status='pending'",
                (now_epoch, worker_id, token, now, row["observation_id"]),
            )
            if cursor.rowcount != 1:
                continue
            db.execute(
                "INSERT INTO queue_events(observation_id,event_type,created_at,detail) VALUES(?,?,?,?)",
                (row["observation_id"], "claimed", now, worker_id),
            )
            claimed.append({
                "observation_id": row["observation_id"],
                "attempts": row["attempts"] + 1,
                "claim_token": token,
                "payload": json.loads(row["payload_json"]),
            })
        db.commit()
    return claimed


def renew_claim(path: str | Path, observation_id: str, claim_token: str, *, lease_seconds: int = 300) -> bool:
    """Renew a live claim. A stale token can never extend another worker's lease."""
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    now_epoch, now = time.time(), utc_now()
    cutoff = now_epoch - lease_seconds
    with _connection(path) as db:
        _init(db)
        cursor = db.execute(
            "UPDATE observation_queue SET locked_at=?,updated_at=? WHERE observation_id=? AND status='processing' AND claim_token=? AND locked_at>?",
            (now_epoch, now, observation_id, claim_token, cutoff),
        )
        if cursor.rowcount == 1:
            db.execute(
                "INSERT INTO queue_events(observation_id,event_type,created_at,detail) VALUES(?,?,?,?)",
                (observation_id, "lease_renewed", now, claim_token),
            )
            return True
    return False


def acknowledge(path: str | Path, observation_id: str, claim_token: str | None = None, *, lease_seconds: int = 300) -> bool:
    """Acknowledge only the current claim; repeated acknowledgement by that token is safe."""
    if not claim_token or lease_seconds <= 0:
        return False
    now_epoch, now = time.time(), utc_now()
    cutoff = now_epoch - lease_seconds
    with _connection(path) as db:
        _init(db)
        row = db.execute(
            "SELECT status,claim_token,locked_at FROM observation_queue WHERE observation_id=?", (observation_id,)
        ).fetchone()
        if not row or row["claim_token"] != claim_token:
            return False
        if row["status"] == "processed":
            return True
        if row["status"] != "processing" or row["locked_at"] is None or row["locked_at"] <= cutoff:
            return False
        cursor = db.execute(
            "UPDATE observation_queue SET status='processed',locked_at=NULL,worker_id=NULL,last_error=NULL,updated_at=? WHERE observation_id=? AND status='processing' AND claim_token=? AND locked_at>?",
            (now, observation_id, claim_token, cutoff),
        )
        if cursor.rowcount != 1:
            return False
        db.execute(
            "INSERT INTO queue_events(observation_id,event_type,created_at) VALUES(?,?,?)",
            (observation_id, "acknowledged", now),
        )
    return True


def fail(path: str | Path, observation_id: str, claim_token: str, error: str | None = None, *, lease_seconds: int = 300, max_attempts: int = 5, base_delay_seconds: int = 30) -> str:
    """Release only the current claim; legacy tokenless calls are rejected safely."""
    if error is None:
        # Preserve the former call shape without allowing an unfenced state change.
        return "stale_claim"
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    now_epoch, now = time.time(), utc_now()
    cutoff = now_epoch - lease_seconds
    error = str(error)[:2000]
    with _connection(path) as db:
        _init(db)
        row = db.execute(
            "SELECT status,attempts,claim_token FROM observation_queue WHERE observation_id=?", (observation_id,)
        ).fetchone()
        if not row:
            return "not_found"
        live = db.execute("SELECT locked_at FROM observation_queue WHERE observation_id=?", (observation_id,)).fetchone()
        if row["status"] != "processing" or row["claim_token"] != claim_token or live["locked_at"] is None or live["locked_at"] <= cutoff:
            return "stale_claim"
        attempts = int(row["attempts"])
        if attempts >= max_attempts:
            status, available = "dead_letter", now_epoch
        else:
            status, available = "pending", now_epoch + base_delay_seconds * (2 ** max(0, attempts - 1))
        cursor = db.execute(
            "UPDATE observation_queue SET status=?,available_at=?,locked_at=NULL,worker_id=NULL,claim_token=NULL,last_error=?,updated_at=? WHERE observation_id=? AND status='processing' AND claim_token=? AND locked_at>?",
            (status, available, error, now, observation_id, claim_token, cutoff),
        )
        if cursor.rowcount != 1:
            return "stale_claim"
        db.execute(
            "INSERT INTO queue_events(observation_id,event_type,created_at,detail) VALUES(?,?,?,?)",
            (observation_id, status, now, error),
        )
    return status


def recover_expired(path: str | Path, *, lease_seconds: int = 300, max_attempts: int = 5) -> int:
    """Recover expired leases; invalidates their fencing tokens before requeueing."""
    cutoff, now_epoch, now = time.time() - lease_seconds, time.time(), utc_now()
    recovered = 0
    with _connection(path) as db:
        _init(db)
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT observation_id,attempts FROM observation_queue WHERE status='processing' AND locked_at<=?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            status = "dead_letter" if row["attempts"] >= max_attempts else "pending"
            cursor = db.execute(
                "UPDATE observation_queue SET status=?,available_at=?,locked_at=NULL,worker_id=NULL,claim_token=NULL,last_error=?,updated_at=? WHERE observation_id=? AND status='processing' AND locked_at<=?",
                (status, now_epoch, "processing lease expired", now, row["observation_id"], cutoff),
            )
            if cursor.rowcount != 1:
                continue
            recovered += 1
            db.execute(
                "INSERT INTO queue_events(observation_id,event_type,created_at,detail) VALUES(?,?,?,?)",
                (row["observation_id"], "lease_recovered", now, status),
            )
        db.commit()
    return recovered


def stats(path: str | Path) -> dict[str, int]:
    with _connection(path) as db:
        _init(db)
        rows = db.execute("SELECT status,count(*) AS n FROM observation_queue GROUP BY status").fetchall()
    result = {key: 0 for key in ("pending", "processing", "processed", "dead_letter", "total")}
    for row in rows:
        result[row["status"]] = int(row["n"])
        result["total"] += int(row["n"])
    return result


def events(path: str | Path, observation_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    with _connection(path) as db:
        _init(db)
        if observation_id:
            rows = db.execute(
                "SELECT observation_id,event_type,created_at,detail FROM queue_events WHERE observation_id=? ORDER BY event_id DESC LIMIT ?",
                (observation_id, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT observation_id,event_type,created_at,detail FROM queue_events ORDER BY event_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(row) for row in rows]
