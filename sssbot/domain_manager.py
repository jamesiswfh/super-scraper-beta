"""Per-domain request governance and conditional-response cache for SSSBOT."""
from __future__ import annotations

import email.utils
import math
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class AcquisitionDeferred(RuntimeError):
    """A source request is deliberately deferred by its access policy.

    Structured fields expose safe cooldown diagnostics without retaining raw
    response headers or retrying around publisher limits.
    """
    def __init__(self, message: str, *, domain: str | None = None,
                 cooldown_seconds: int | None = None,
                 cooldown_source: str | None = None,
                 publisher_retry_after_seconds: int | None = None,
                 retry_after_header_present: bool | None = None):
        super().__init__(message)
        self.domain = domain
        self.cooldown_seconds = cooldown_seconds
        self.cooldown_source = cooldown_source
        self.publisher_retry_after_seconds = publisher_retry_after_seconds
        self.retry_after_header_present = retry_after_header_present


def _utc(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(epoch or time.time(), timezone.utc).isoformat()


def retry_after_seconds(value: str | None, *, now: float | None = None) -> int | None:
    """Parse Retry-After as delta-seconds or an HTTP date."""
    if not value:
        return None
    try:
        return max(0, int(value.strip()))
    except (TypeError, ValueError):
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0, int(parsed.timestamp() - (now or time.time())))
    except (TypeError, ValueError, OverflowError):
        return None


class DomainManager:
    """SQLite-backed request gate shared by every SSSBOT acquisition module.

    Defaults are deliberately conservative. A domain can be slowed or paused,
    but this component never attempts to work around an access restriction.
    """

    def __init__(self, db_path: str | Path, policy: dict[str, Any] | None = None):
        self.db_path = str(db_path)
        self.policy = {
            "minimum_interval_seconds": 1800,
            "maximum_requests_per_hour": 2,
            "request_lease_seconds": 60,
            "backoff_base_seconds": 300,
            "backoff_max_seconds": 86400,
            **(policy or {}),
        }
        if int(self.policy["minimum_interval_seconds"]) < 0:
            raise ValueError("minimum_interval_seconds must be >= 0")
        if int(self.policy["maximum_requests_per_hour"]) < 1:
            raise ValueError("maximum_requests_per_hour must be >= 1")
        self._init()

    def _connect(self) -> sqlite3.Connection:
        path = Path(self.db_path).expanduser()
        if self.db_path != ":memory:" and path.parent != Path("."):
            path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA busy_timeout=30000")
        return db

    def _init(self) -> None:
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS sssbot_domains (
                    domain TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'active',
                    min_interval_seconds INTEGER NOT NULL,
                    max_requests_per_hour INTEGER NOT NULL,
                    last_request_at REAL,
                    last_success_at REAL,
                    blocked_until REAL,
                    in_flight_until REAL,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    last_status_code INTEGER,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS sssbot_domain_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at REAL NOT NULL,
                    status_code INTEGER,
                    detail TEXT
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_sssbot_domain_events_time ON sssbot_domain_events(domain, occurred_at)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS sssbot_resource_cache (
                    url TEXT PRIMARY KEY,
                    final_url TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    body BLOB NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

    @staticmethod
    def domain_for(url: str) -> str:
        host = urlsplit(url).hostname
        if not host:
            raise ValueError("URL has no hostname")
        return host.rstrip(".").lower()

    def _effective_policy(self, overrides: dict[str, Any] | None) -> tuple[int, int]:
        merged = {**self.policy, **(overrides or {})}
        interval = int(merged["minimum_interval_seconds"])
        hourly = int(merged["maximum_requests_per_hour"])
        if interval < 0 or hourly < 1:
            raise ValueError("Invalid per-domain request policy")
        return interval, hourly

    def can_request(self, url: str, *, overrides: dict[str, Any] | None = None,
                    now: float | None = None) -> tuple[bool, str]:
        """Read-only preflight matching reserve() without consuming a request slot."""
        domain = self.domain_for(url)
        current = time.time() if now is None else now
        interval, hourly = self._effective_policy(overrides)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM sssbot_domains WHERE domain=?", (domain,)
            ).fetchone()
            if row is None:
                return True, "permitted"
            if row["status"] in ("access_restricted", "auth_required", "disabled"):
                return False, f"domain status is {row['status']}"
            if row["blocked_until"] and row["blocked_until"] > current:
                return False, f"cooldown active for {int(row['blocked_until'] - current)} seconds"
            if row["in_flight_until"] and row["in_flight_until"] > current:
                return False, "another request is already in flight"
            last = row["last_request_at"]
            if last is not None and current - float(last) < interval:
                wait = max(1, math.ceil(interval - (current - float(last))))
                return False, f"minimum request interval; retry in {wait} seconds"
            count = db.execute(
                "SELECT COUNT(*) FROM sssbot_domain_events "
                "WHERE domain=? AND event_type='request_started' AND occurred_at>?",
                (domain, current - 3600),
            ).fetchone()[0]
            if int(count) >= hourly:
                return False, "hourly request budget exhausted"
        return True, "permitted"

    def reserve(self, url: str, *, overrides: dict[str, Any] | None = None,
                now: float | None = None) -> tuple[bool, str]:
        """Atomically reserve one request slot or return a human-readable reason."""
        domain = self.domain_for(url)
        current = time.time() if now is None else now
        interval, hourly = self._effective_policy(overrides)
        lease = int({**self.policy, **(overrides or {})}["request_lease_seconds"])
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT OR IGNORE INTO sssbot_domains
                (domain,status,min_interval_seconds,max_requests_per_hour,updated_at)
                VALUES(?,?,?,?,?)""",
                (domain, "active", interval, hourly, _utc(current)),
            )
            row = db.execute("SELECT * FROM sssbot_domains WHERE domain=?", (domain,)).fetchone()
            if row["status"] in ("access_restricted", "auth_required", "disabled"):
                return False, f"domain status is {row['status']}"
            if row["blocked_until"] and row["blocked_until"] > current:
                return False, f"cooldown active for {int(row['blocked_until'] - current)} seconds"
            if row["in_flight_until"] and row["in_flight_until"] > current:
                return False, "another request is already in flight"
            last = row["last_request_at"]
            if last is not None and current - float(last) < interval:
                wait = max(1, math.ceil(interval - (current - float(last))))
                return False, f"minimum request interval; retry in {wait} seconds"
            count = db.execute(
                "SELECT COUNT(*) FROM sssbot_domain_events WHERE domain=? AND event_type='request_started' AND occurred_at>?",
                (domain, current - 3600),
            ).fetchone()[0]
            if int(count) >= hourly:
                return False, "hourly request budget exhausted"
            db.execute(
                """UPDATE sssbot_domains SET status='active',min_interval_seconds=?,
                max_requests_per_hour=?,last_request_at=?,in_flight_until=?,
                request_count=request_count+1,updated_at=? WHERE domain=?""",
                (interval, hourly, current, current + lease, _utc(current), domain),
            )
            db.execute(
                "INSERT INTO sssbot_domain_events(domain,event_type,occurred_at) VALUES(?,?,?)",
                (domain, "request_started", current),
            )
        return True, "permitted"

    def reserve_redirect(self, url: str, *, overrides: dict[str, Any] | None = None,
                         now: float | None = None) -> tuple[bool, str]:
        """Reserve an HTTP redirect follow-up.

        Redirect hops remain subject to domain status, cooldown, in-flight
        protection and the rolling hourly request budget. When no explicit
        per-source minimum interval is supplied, the engine waives only its
        own inter-request delay for the immediate redirect continuation.
        An explicit source interval is always respected.
        """
        policy = dict(overrides or {})
        if "minimum_interval_seconds" not in policy:
            policy["minimum_interval_seconds"] = 0
        return self.reserve(url, overrides=policy, now=now)

    def complete(self, url: str, status_code: int, headers: Any = None,
                 *, now: float | None = None,
                 overrides: dict[str, Any] | None = None) -> None:
        domain = self.domain_for(url)
        current = time.time() if now is None else now
        headers = headers or {}
        effective = {**self.policy, **(overrides or {})}
        header_map = {str(key).lower(): str(value) for key, value in headers.items()}
        retry = retry_after_seconds(header_map.get("retry-after"), now=current)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT consecutive_failures FROM sssbot_domains WHERE domain=?", (domain,)).fetchone()
            failures = int(row["consecutive_failures"]) if row else 0
            status, blocked, error = "active", None, None
            event = "response"
            if status_code == 429:
                delay = retry if retry is not None else int(effective["backoff_base_seconds"])
                blocked, status, event = current + delay, "rate_limited", "rate_limited"
                error = f"HTTP 429; retry after {delay} seconds"
            elif status_code == 403:
                status, event = "access_restricted", "access_restricted"
                error = "HTTP 403; automatic requests suspended pending review"
            elif status_code == 401:
                status, event = "auth_required", "auth_required"
                error = "HTTP 401; authentication review required"
            elif 500 <= status_code <= 599:
                failures += 1
                delay = min(
                    int(effective["backoff_max_seconds"]),
                    int(effective["backoff_base_seconds"]) * (2 ** min(failures - 1, 12)),
                )
                blocked, status, event = current + delay, "cooling_down", "server_error"
                error = f"HTTP {status_code}; cooldown {delay} seconds"
            elif 200 <= status_code < 300 or status_code == 304:
                db.execute(
                    """UPDATE sssbot_domains SET status='active',blocked_until=NULL,
                    in_flight_until=NULL,consecutive_failures=0,success_count=success_count+1,
                    last_success_at=?,last_status_code=?,last_error=NULL,updated_at=? WHERE domain=?""",
                    (current, status_code, _utc(current), domain),
                )
                db.execute(
                    "INSERT INTO sssbot_domain_events(domain,event_type,occurred_at,status_code) VALUES(?,?,?,?)",
                    (domain, "success" if status_code != 304 else "not_modified", current, status_code),
                )
                return
            db.execute(
                """UPDATE sssbot_domains SET status=?,blocked_until=?,in_flight_until=NULL,
                consecutive_failures=?,last_status_code=?,last_error=?,updated_at=? WHERE domain=?""",
                (status, blocked, failures, status_code, error, _utc(current), domain),
            )
            db.execute(
                "INSERT INTO sssbot_domain_events(domain,event_type,occurred_at,status_code,detail) VALUES(?,?,?,?,?)",
                (domain, event, current, status_code, error),
            )

    def fail(self, url: str, error: str, *, now: float | None = None,
             overrides: dict[str, Any] | None = None) -> None:
        domain = self.domain_for(url)
        current = time.time() if now is None else now
        effective = {**self.policy, **(overrides or {})}
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT consecutive_failures FROM sssbot_domains WHERE domain=?", (domain,)).fetchone()
            failures = (int(row["consecutive_failures"]) if row else 0) + 1
            delay = min(
                int(effective["backoff_max_seconds"]),
                int(effective["backoff_base_seconds"]) * (2 ** min(failures - 1, 12)),
            )
            detail = str(error)[:1000]
            db.execute(
                """UPDATE sssbot_domains SET status='cooling_down',blocked_until=?,
                in_flight_until=NULL,consecutive_failures=?,last_error=?,updated_at=? WHERE domain=?""",
                (current + delay, failures, detail, _utc(current), domain),
            )
            db.execute(
                "INSERT INTO sssbot_domain_events(domain,event_type,occurred_at,detail) VALUES(?,?,?,?)",
                (domain, "request_error", current, detail),
            )

    def release(self, url: str, *, detail: str = "request abandoned") -> None:
        domain = self.domain_for(url)
        with self._connect() as db:
            db.execute(
                "UPDATE sssbot_domains SET in_flight_until=NULL,last_error=?,updated_at=? WHERE domain=?",
                (detail[:1000], _utc(), domain),
            )

    def get_cache(self, url: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM sssbot_resource_cache WHERE url=?", (url,)).fetchone()
        return dict(row) if row else None

    def put_cache(self, url: str, final_url: str, body: bytes, headers: Any) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO sssbot_resource_cache(url,final_url,etag,last_modified,body,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET
                final_url=excluded.final_url,etag=excluded.etag,
                last_modified=excluded.last_modified,body=excluded.body,updated_at=excluded.updated_at""",
                (url, final_url, headers.get("ETag") or headers.get("etag"), headers.get("Last-Modified") or headers.get("last-modified"), sqlite3.Binary(body), _utc()),
            )

    def resume(self, domain: str, *, permission_confirmed: bool = False) -> None:
        """Resume a manually reviewed domain only after permission is confirmed."""
        if not permission_confirmed:
            raise ValueError("Explicit permission confirmation is required to resume a domain")
        value = domain.strip().lower().rstrip(".")
        if "://" in value:
            value = self.domain_for(value)
        if not value or "/" in value:
            raise ValueError("Provide a hostname, not a URL path")
        now = time.time()
        interval, hourly = self._effective_policy(None)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT OR IGNORE INTO sssbot_domains
                (domain,status,min_interval_seconds,max_requests_per_hour,updated_at)
                VALUES(?,?,?,?,?)""",
                (value, "active", interval, hourly, _utc(now)),
            )
            db.execute(
                """UPDATE sssbot_domains SET status='active',blocked_until=NULL,
                in_flight_until=NULL,consecutive_failures=0,last_error=NULL,updated_at=?
                WHERE domain=?""",
                (_utc(now), value),
            )
            db.execute(
                "INSERT INTO sssbot_domain_events(domain,event_type,occurred_at,detail) VALUES(?,?,?,?)",
                (value, "manually_resumed", now, "Operator confirmed permission to resume"),
            )

    def stats(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT domain,status,request_count,success_count,consecutive_failures,
                last_status_code,last_request_at,last_success_at,blocked_until,last_error
                FROM sssbot_domains ORDER BY domain"""
            ).fetchall()
        return [dict(row) for row in rows]


    def export_request_budget(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Export minimal rolling hourly request timestamps and interval state."""
        current = time.time() if now is None else now
        cutoff = current - 3600
        with self._connect() as db:
            domains = db.execute(
                """SELECT domain,last_request_at FROM sssbot_domains
                WHERE last_request_at IS NOT NULL OR domain IN
                (SELECT DISTINCT domain FROM sssbot_domain_events
                 WHERE event_type='request_started' AND occurred_at>?)
                ORDER BY domain""", (cutoff,),
            ).fetchall()
            result = []
            for row in domains:
                events = db.execute(
                    """SELECT occurred_at FROM sssbot_domain_events
                    WHERE domain=? AND event_type='request_started' AND occurred_at>?
                    ORDER BY occurred_at""", (row['domain'], cutoff),
                ).fetchall()
                result.append({
                    "domain": row['domain'],
                    "last_request_at": float(row['last_request_at']) if row['last_request_at'] is not None else None,
                    "request_started_at": [float(event['occurred_at']) for event in events],
                })
        return result

    def restore_request_budget(self, records: list[dict[str, Any]], *, now: float | None = None) -> int:
        """Restore rolling request timestamps before acquisition on a fresh runner."""
        import math
        import re
        if not isinstance(records, list):
            raise ValueError("Request-budget state must be a list")
        current = time.time() if now is None else now
        cutoff = current - 3600
        validated = []
        for record in records:
            if not isinstance(record, dict):
                raise ValueError("Each request-budget record must be an object")
            domain = record.get("domain")
            if (not isinstance(domain, str) or not re.fullmatch(r"[a-z0-9.-]+", domain)
                    or domain.startswith(".") or domain.endswith(".") or ".." in domain):
                raise ValueError("Request-budget record contains an invalid domain")
            last = record.get("last_request_at")
            if last is not None and (isinstance(last, bool) or not isinstance(last, (int, float))
                    or not math.isfinite(float(last)) or float(last) > current + 300):
                raise ValueError("Request-budget record contains an invalid last-request timestamp")
            events = record.get("request_started_at")
            if not isinstance(events, list):
                raise ValueError("Request-budget record is missing request timestamps")
            timestamps = []
            for event_time in events:
                if (isinstance(event_time, bool) or not isinstance(event_time, (int, float))
                        or not math.isfinite(float(event_time)) or float(event_time) > current + 300):
                    raise ValueError("Request-budget record contains an invalid event timestamp")
                if float(event_time) > cutoff:
                    timestamps.append(float(event_time))
            validated.append((domain, float(last) if last is not None else None, timestamps))
        interval, hourly = self._effective_policy(None)
        restored_events = 0
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for domain, last, timestamps in validated:
                db.execute("""INSERT OR IGNORE INTO sssbot_domains
                    (domain,status,min_interval_seconds,max_requests_per_hour,updated_at)
                    VALUES(?,?,?,?,?)""", (domain, "active", interval, hourly, _utc(current)))
                row = db.execute("SELECT last_request_at FROM sssbot_domains WHERE domain=?", (domain,)).fetchone()
                previous = row["last_request_at"]
                candidates = [float(value) for value in (previous, last) if value is not None]
                if candidates:
                    db.execute("UPDATE sssbot_domains SET last_request_at=?,updated_at=? WHERE domain=?",
                               (max(candidates), _utc(current), domain))
                requested_counts: dict[float, int] = {}
                for occurred_at in timestamps:
                    requested_counts[occurred_at] = requested_counts.get(occurred_at, 0) + 1
                for occurred_at, requested_count in requested_counts.items():
                    existing_count = db.execute("""SELECT COUNT(*) FROM sssbot_domain_events
                        WHERE domain=? AND event_type='request_started' AND occurred_at=?""",
                        (domain, occurred_at)).fetchone()[0]
                    for _ in range(max(0, requested_count - int(existing_count))):
                        db.execute("""INSERT INTO sssbot_domain_events
                            (domain,event_type,occurred_at,detail) VALUES(?,?,?,?)""",
                            (domain, "request_started", occurred_at,
                             "Restored cross-run request-budget timestamp"))
                        restored_events += 1
        return restored_events
    def export_cooldowns(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Return only active temporary domain cooldowns for durable storage."""
        current = time.time() if now is None else now
        with self._connect() as db:
            rows = db.execute(
                """SELECT domain,status,blocked_until,last_status_code
                FROM sssbot_domains
                WHERE blocked_until IS NOT NULL AND blocked_until > ?
                  AND status IN ('rate_limited','cooling_down')
                ORDER BY domain""",
                (current,),
            ).fetchall()
        return [
            {"domain": row["domain"], "cooldown_until": float(row["blocked_until"]),
             "reason": row["status"], "last_status_code": row["last_status_code"]}
            for row in rows
        ]

    def restore_cooldowns(self, records: list[dict[str, Any]], *,
                          now: float | None = None) -> int:
        """Restore unexpired temporary cooldowns without restoring request history."""
        import math
        import re

        if not isinstance(records, list):
            raise ValueError("Cooldown state must be a list")
        current = time.time() if now is None else now
        restored = 0
        interval, hourly = self._effective_policy(None)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for record in records:
                if not isinstance(record, dict):
                    raise ValueError("Each cooldown record must be an object")
                domain = record.get("domain")
                until = record.get("cooldown_until")
                reason = record.get("reason")
                status_code = record.get("last_status_code")
                if (not isinstance(domain, str)
                        or not re.fullmatch(r"[a-z0-9.-]+", domain)
                        or domain.startswith(".") or domain.endswith(".")
                        or ".." in domain):
                    raise ValueError("Cooldown record contains an invalid domain")
                if (isinstance(until, bool) or not isinstance(until, (int, float))
                        or not math.isfinite(float(until))):
                    raise ValueError("Cooldown record contains an invalid expiry")
                if reason not in {"rate_limited", "cooling_down"}:
                    raise ValueError("Cooldown record contains an unsupported reason")
                # This field is diagnostic metadata from the most recent response,
                # not the reason the cooldown exists. Older state files may therefore
                # contain any valid HTTP status (including 2xx) beside a cooldown.
                if status_code is not None and (
                    isinstance(status_code, bool) or not isinstance(status_code, int)
                    or not 100 <= status_code <= 599
                ):
                    raise ValueError("Cooldown record contains an invalid status code")
                expiry = float(until)
                if expiry <= current:
                    continue
                db.execute(
                    """INSERT OR IGNORE INTO sssbot_domains
                    (domain,status,min_interval_seconds,max_requests_per_hour,
                     blocked_until,last_status_code,last_error,updated_at)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (domain, reason, interval, hourly, expiry, status_code,
                     "Restored publisher cooldown", _utc(current)),
                )
                row = db.execute(
                    "SELECT blocked_until FROM sssbot_domains WHERE domain=?",
                    (domain,),
                ).fetchone()
                if row["blocked_until"] is None or float(row["blocked_until"]) < expiry:
                    db.execute(
                        """UPDATE sssbot_domains SET status=?,blocked_until=?,
                        in_flight_until=NULL,last_status_code=?,last_error=?,
                        updated_at=? WHERE domain=?""",
                        (reason, expiry, status_code, "Restored publisher cooldown",
                         _utc(current), domain),
                    )
                restored += 1
        return restored
