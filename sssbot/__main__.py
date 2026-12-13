"""SSSBOT command line."""
import argparse
import json
import logging
import sys
from pathlib import Path

from .rss import run, emit_new_items_with_outcomes, collect_feed_results, _dedupe_with_state, _unseen_with_state
from .observation import to_observation
from .queue import enqueue_with_status, claim, acknowledge, fail, recover_expired, stats
from .worker import load_handler, run_worker
from .domain_manager import DomainManager


def _load_config(path: str):
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return None
    if not isinstance(config, dict):
        print("Config must be a JSON object", file=sys.stderr)
        return None
    if not isinstance(config.get("feeds", []), list):
        print("Config 'feeds' must be a list", file=sys.stderr)
        return None
    return config


def _queue_path(config: dict) -> str:
    return str(config.get("defaults", {}).get("queue_db", ".sssbot_observation_queue.sqlite"))


def main() -> int:
    parser = argparse.ArgumentParser(prog="sssbot", description="SSSBOT safe acquisition utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    rss = sub.add_parser("rss", help="Collect new RSS/Atom records")
    rss.add_argument("--config", required=True)
    validate = sub.add_parser("rss-validate", help="Fetch and parse a bounded batch of RSS/Atom candidate feeds")
    validate.add_argument("--config", required=True)
    validate.add_argument("--limit", type=int, default=10, help="Maximum number of feeds to validate in this run")
    validate.add_argument("--offset", type=int, default=0, help="Zero-based catalogue offset for batch validation")
    obs = sub.add_parser("observations", help="Collect and emit normalized BOT observation records")
    obs.add_argument("--config", required=True)
    reliable = sub.add_parser("queue-collect", help="Collect feeds and persist observations in the durable queue")
    reliable.add_argument("--config", required=True)

    domain_stats = sub.add_parser("domain-stats", help="Show per-domain request and access health")
    domain_stats.add_argument("--db", default=".sssbot_rss_state.sqlite")
    domain_resume = sub.add_parser("domain-resume", help="Resume a manually reviewed domain")
    domain_resume.add_argument("--db", default=".sssbot_rss_state.sqlite")
    domain_resume.add_argument("--domain", required=True)
    domain_resume.add_argument("--confirm-permission", action="store_true", help="Confirm that access permission has been reviewed")

    qstats = sub.add_parser("queue-stats", help="Show durable observation queue counts")
    qstats.add_argument("--db", default=".sssbot_observation_queue.sqlite")
    qclaim = sub.add_parser("queue-claim", help="Claim observations for downstream BOT processing")
    qclaim.add_argument("--db", default=".sssbot_observation_queue.sqlite")
    qclaim.add_argument("--worker", default="bot-worker")
    qclaim.add_argument("--limit", type=int, default=1)
    qack = sub.add_parser("queue-ack", help="Acknowledge successful BOT ingestion")
    qack.add_argument("--db", default=".sssbot_observation_queue.sqlite")
    qack.add_argument("--observation-id", required=True)
    qack.add_argument("--claim-token", required=True, help="Fencing token returned by queue-claim")
    qfail = sub.add_parser("queue-fail", help="Release failed processing for retry")
    qfail.add_argument("--db", default=".sssbot_observation_queue.sqlite")
    qfail.add_argument("--observation-id", required=True)
    qfail.add_argument("--claim-token", required=True, help="Fencing token returned by queue-claim")
    qfail.add_argument("--error", required=True)
    qfail.add_argument("--max-attempts", type=int, default=5)
    qfail.add_argument("--base-delay-seconds", type=int, default=30)
    recover = sub.add_parser("queue-recover", help="Recover expired processing leases")
    recover.add_argument("--db", default=".sssbot_observation_queue.sqlite")
    recover.add_argument("--lease-seconds", type=int, default=300)
    recover.add_argument("--max-attempts", type=int, default=5)

    worker = sub.add_parser("queue-worker", help="Run automatic queue delivery using a configured BOT handler")
    worker.add_argument("--db", default=".sssbot_observation_queue.sqlite")
    worker.add_argument("--handler", required=True, help="Python callable as module:function")
    worker.add_argument("--worker-id", default=None)
    worker.add_argument("--batch-size", type=int, default=1)
    worker.add_argument("--poll-seconds", type=float, default=5)
    worker.add_argument("--lease-seconds", type=int, default=300)
    worker.add_argument("--max-attempts", type=int, default=5)
    worker.add_argument("--base-delay-seconds", type=int, default=30)
    worker.add_argument("--once", action="store_true", help="Process at most one batch and exit")

    args = parser.parse_args()

    if args.command == "queue-worker":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        try:
            handler = load_handler(args.handler)
        except Exception as exc:
            print(f"Handler load error: {exc}", file=sys.stderr)
            return 2
        return run_worker(
            args.db, handler, worker_id=args.worker_id, batch_size=args.batch_size,
            poll_seconds=args.poll_seconds, lease_seconds=args.lease_seconds,
            max_attempts=args.max_attempts, base_delay_seconds=args.base_delay_seconds,
            once=args.once,
        )
    if args.command == "domain-stats":
        print(json.dumps(DomainManager(args.db).stats(), indent=2))
        return 0
    if args.command == "domain-resume":
        try:
            DomainManager(args.db).resume(args.domain, permission_confirmed=args.confirm_permission)
        except ValueError as exc:
            print(f"Domain resume refused: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"domain": args.domain, "status": "active", "permission_confirmed": True}))
        return 0
    if args.command == "queue-stats":
        print(json.dumps(stats(args.db), indent=2))
        return 0
    if args.command == "queue-claim":
        print(json.dumps(claim(args.db, worker_id=args.worker, limit=args.limit), ensure_ascii=False))
        return 0
    if args.command == "queue-ack":
        ok = acknowledge(args.db, args.observation_id, args.claim_token)
        print(json.dumps({"acknowledged": ok, "observation_id": args.observation_id}))
        return 0 if ok else 1
    if args.command == "queue-fail":
        status = fail(args.db, args.observation_id, args.claim_token, args.error, max_attempts=args.max_attempts, base_delay_seconds=args.base_delay_seconds)
        print(json.dumps({"status": status, "observation_id": args.observation_id}))
        return 0 if status in ("pending", "dead_letter") else 1
    if args.command == "queue-recover":
        count = recover_expired(args.db, lease_seconds=args.lease_seconds, max_attempts=args.max_attempts)
        print(json.dumps({"recovered": count}))
        return 0

    config = _load_config(args.config)
    if config is None:
        return 2
    if args.command == "rss":
        return run(config)
    if args.command == "rss-validate":
        if args.limit < 1:
            print("--limit must be at least 1", file=sys.stderr)
            return 2
        if args.offset < 0:
            print("--offset must be zero or greater", file=sys.stderr)
            return 2
        candidates = config.get("feeds", [])[args.offset:args.offset + args.limit]
        validation_config = {**config, "feeds": [{**feed, "enabled": True} for feed in candidates]}
        items, outcomes = collect_feed_results(validation_config)
        report = {
            "offset": args.offset,
            "limit": args.limit,
            "validated": len(outcomes),
            "valid": sum(x["status"] == "success" for x in outcomes),
            "deferred": sum(x["status"] == "deferred" for x in outcomes),
            "failed": sum(x["status"] == "failed" for x in outcomes),
            "items_found": len(items),
            "outcomes": outcomes,
        }
        print(json.dumps(report, ensure_ascii=False))
        return 1 if report["failed"] else 0
    if args.command == "observations":
        items, outcomes, failures = emit_new_items_with_outcomes(config)
        for item in items:
            print(json.dumps(to_observation(item), ensure_ascii=False))
        print(json.dumps({"feed_outcomes": outcomes, "feed_failures": failures}), file=sys.stderr)
        return 1 if failures else 0
    if args.command == "queue-collect":
        items, outcomes = collect_feed_results(config)
        queue_db = _queue_path(config)
        state_db = config.get("defaults", {}).get("state_db", ".sssbot_rss_state.sqlite")
        try:
            queue_items = _unseen_with_state(items, state_db)
        except Exception as exc:
            queue_items = items
            print(f"[SSSBOT QUEUE] Could not read RSS dedupe state; attempting idempotent enqueue: {exc}", file=sys.stderr)
        enqueue_requests = 0
        inserted = 0
        already_present = 0
        enqueue_failures = []
        for item in queue_items:
            try:
                _observation_id, was_inserted = enqueue_with_status(queue_db, to_observation(item))
                enqueue_requests += 1
                if was_inserted:
                    inserted += 1
                else:
                    already_present += 1
            except Exception as exc:
                enqueue_failures.append({"entry_id": item.get("entry_id"), "error": f"{type(exc).__name__}: {exc}"})
                print(f"[SSSBOT QUEUE] {item.get('entry_id')}: {exc}", file=sys.stderr)
        state_error = None
        # Mark RSS entries as seen only after every enqueue succeeds. Queue inserts are
        # fingerprint-idempotent, so a partial run can be safely retried.
        if not enqueue_failures:
            try:
                _dedupe_with_state(queue_items, state_db)
            except Exception as exc:
                state_error = f"{type(exc).__name__}: {exc}"
                print(f"[SSSBOT QUEUE] Could not persist RSS dedupe state: {state_error}", file=sys.stderr)
        try:
            queue_stats = stats(queue_db)
        except Exception as exc:
            queue_stats = None
            enqueue_failures.append({"error": f"Queue stats failed: {type(exc).__name__}: {exc}"})
        feed_failures = sum(outcome["status"] in ("deferred", "failed") for outcome in outcomes)
        print(json.dumps({
            "collected": len(items), "queue_candidates": len(queue_items),
            "enqueue_requests": enqueue_requests, "inserted": inserted,
            "already_present": already_present,
            "feed_outcomes": outcomes, "feed_failures": feed_failures,
            "enqueue_failures": enqueue_failures, "dedupe_state_error": state_error,
            "queue": queue_stats,
        }, ensure_ascii=False))
        return 1 if feed_failures or enqueue_failures or state_error else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
