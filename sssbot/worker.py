"""Queue worker that delivers persisted observations to a BOT handler.

Handler contract: callable(payload: dict) -> None. Return means accepted/processed;
raise an exception to trigger retry. Handlers should be idempotent because retries
can occur after downstream side effects but before queue acknowledgement.
"""
from __future__ import annotations

import importlib
import logging
import socket
import threading
import time
from typing import Callable, Any

from .queue import claim, acknowledge, fail, recover_expired, renew_claim

log = logging.getLogger("sssbot.worker")


def load_handler(spec: str) -> Callable[[dict[str, Any]], Any]:
    """Load handler using module:function syntax."""
    module_name, sep, attribute = spec.partition(":")
    if not sep or not module_name or not attribute:
        raise ValueError("Handler must use module:function syntax")
    module = importlib.import_module(module_name)
    handler = getattr(module, attribute)
    if not callable(handler):
        raise TypeError(f"Handler {spec!r} is not callable")
    return handler


def _lease_heartbeat(db: str, observation_id: str, token: str, lease_seconds: int):
    """Return stop/lost events and a heartbeat thread for one in-flight handler."""
    stop = threading.Event()
    lost = threading.Event()
    interval = max(0.1, lease_seconds / 3)

    def beat():
        while not stop.wait(interval):
            try:
                if not renew_claim(db, observation_id, token, lease_seconds=lease_seconds):
                    lost.set()
                    log.error("Lease renewal rejected for observation %s", observation_id)
                    return
            except Exception:  # noqa: BLE001
                lost.set()
                log.exception("Lease renewal failed for observation %s", observation_id)
                return

    thread = threading.Thread(target=beat, name=f"sssbot-lease-{observation_id[:8]}", daemon=True)
    thread.start()
    return stop, lost, thread


def process_batch(db: str, handler: Callable[[dict[str, Any]], Any], *, worker_id: str, batch_size: int = 1, lease_seconds: int = 300, max_attempts: int = 5, base_delay_seconds: int = 30) -> dict[str, int]:
    """Process up to batch_size items, claiming each immediately before handling it."""
    if batch_size < 1 or lease_seconds <= 0:
        raise ValueError("batch_size and lease_seconds must be positive")
    result = {"claimed": 0, "processed": 0, "retry": 0, "dead_letter": 0}
    for _ in range(batch_size):
        # Never leave later batch members idle under a lease while earlier handlers run.
        items = claim(db, worker_id=worker_id, limit=1)
        if not items:
            break
        item = items[0]
        result["claimed"] += 1
        oid, token = item["observation_id"], item["claim_token"]
        stop, lost, heartbeat = _lease_heartbeat(db, oid, token, lease_seconds)
        handler_error = None
        try:
            handler(item["payload"])
        except Exception as exc:  # noqa: BLE001
            handler_error = exc
        finally:
            stop.set()
            heartbeat.join()

        if lost.is_set():
            log.error("Lease lost while handling observation %s; refusing acknowledgement", oid)
            result["retry"] += 1
            continue

        if handler_error is None:
            if acknowledge(db, oid, token, lease_seconds=lease_seconds):
                result["processed"] += 1
            else:
                log.error("Acknowledgement rejected for observation %s (claim expired or is no longer current)", oid)
                result["retry"] += 1
            continue

        status = fail(
            db, oid, token, f"{type(handler_error).__name__}: {handler_error}",
            lease_seconds=lease_seconds, max_attempts=max_attempts,
            base_delay_seconds=base_delay_seconds,
        )
        if status == "dead_letter":
            result["dead_letter"] += 1
        elif status == "pending":
            result["retry"] += 1
        else:
            log.error("Unable to release failed observation %s (status=%s)", oid, status)
            result["retry"] += 1
    return result


def run_worker(db: str, handler: Callable[[dict[str, Any]], Any], *, worker_id: str | None = None, batch_size: int = 1, poll_seconds: float = 5, lease_seconds: int = 300, max_attempts: int = 5, base_delay_seconds: int = 30, once: bool = False) -> int:
    """Run worker loop; recover stale claims at startup and each poll cycle."""
    if poll_seconds <= 0 or lease_seconds <= 0:
        raise ValueError("poll_seconds and lease_seconds must be positive")
    worker_id = worker_id or f"{socket.gethostname()}-{int(time.time())}"
    recovered = recover_expired(db, lease_seconds=lease_seconds, max_attempts=max_attempts)
    if recovered:
        log.warning("Recovered %d expired processing leases", recovered)
    while True:
        stats = process_batch(
            db, handler, worker_id=worker_id, batch_size=batch_size,
            lease_seconds=lease_seconds, max_attempts=max_attempts,
            base_delay_seconds=base_delay_seconds,
        )
        if once:
            # One-shot jobs must fail if any claimed item was not processed.
            return 1 if (stats["retry"] or stats["dead_letter"] or
                         stats["processed"] != stats["claimed"]) else 0
        recovered = recover_expired(db, lease_seconds=lease_seconds, max_attempts=max_attempts)
        if recovered:
            log.warning("Recovered %d expired processing leases", recovered)
        if not stats["claimed"]:
            time.sleep(poll_seconds)
