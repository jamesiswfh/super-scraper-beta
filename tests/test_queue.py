import sqlite3
import tempfile
import unittest
from pathlib import Path

from sssbot.queue import (
    enqueue, claim, acknowledge, fail, recover_expired, renew_claim, stats, events,
)


class DurableQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "queue.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_enqueue_is_idempotent(self):
        payload = {"fingerprint": "fp-1", "title": "hello"}
        first = enqueue(self.db, payload)
        second = enqueue(self.db, payload)
        self.assertEqual(first, second)
        self.assertEqual(stats(self.db)["pending"], 1)

    def test_claim_ack_is_idempotent_for_same_token(self):
        oid = enqueue(self.db, {"fingerprint": "fp-2", "title": "item"})
        items = claim(self.db, worker_id="test", limit=3)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["observation_id"], oid)
        self.assertEqual(items[0]["attempts"], 1)
        token = items[0]["claim_token"]
        self.assertTrue(acknowledge(self.db, oid, token))
        self.assertTrue(acknowledge(self.db, oid, token))
        self.assertEqual(stats(self.db)["processed"], 1)
        self.assertEqual(claim(self.db), [])

    def test_failure_requeues_and_then_dead_letters(self):
        oid = enqueue(self.db, {"fingerprint": "fp-3"})
        token = claim(self.db)[0]["claim_token"]
        self.assertEqual(fail(self.db, oid, token, "transient", max_attempts=2, base_delay_seconds=0), "pending")
        token = claim(self.db)[0]["claim_token"]
        self.assertEqual(fail(self.db, oid, token, "permanent", max_attempts=2, base_delay_seconds=0), "dead_letter")
        self.assertEqual(stats(self.db)["dead_letter"], 1)

    def test_expired_claim_invalidates_old_token(self):
        oid = enqueue(self.db, {"fingerprint": "fp-4"})
        old_token = claim(self.db)[0]["claim_token"]
        self.assertEqual(recover_expired(self.db, lease_seconds=0), 1)
        self.assertEqual(stats(self.db)["pending"], 1)
        new_claim = claim(self.db)[0]
        self.assertEqual(new_claim["observation_id"], oid)
        self.assertNotEqual(old_token, new_claim["claim_token"])
        self.assertFalse(acknowledge(self.db, oid, old_token))
        self.assertEqual(fail(self.db, oid, old_token, "late failure"), "stale_claim")
        self.assertTrue(acknowledge(self.db, oid, new_claim["claim_token"]))

    def test_renew_claim_extends_only_current_token(self):
        oid = enqueue(self.db, {"fingerprint": "fp-5"})
        token = claim(self.db)[0]["claim_token"]
        self.assertTrue(renew_claim(self.db, oid, token))
        self.assertFalse(renew_claim(self.db, oid, "not-the-token"))
        self.assertFalse(acknowledge(self.db, oid, "not-the-token"))

    def test_missing_and_invalid_ack(self):
        self.assertFalse(acknowledge(self.db, "missing", "token"))
        oid = enqueue(self.db, {"fingerprint": "fp-6"})
        self.assertFalse(acknowledge(self.db, oid, "token"))

    def test_event_history(self):
        oid = enqueue(self.db, {"fingerprint": "fp-7"})
        token = claim(self.db)[0]["claim_token"]
        acknowledge(self.db, oid, token)
        event_types = [e["event_type"] for e in events(self.db, oid)]
        self.assertEqual(event_types, ["acknowledged", "claimed", "enqueued"])

    def test_existing_database_is_migrated(self):
        # Simulate the pre-fencing schema, then let normal queue access upgrade it.
        db = sqlite3.connect(self.db)
        db.execute("""CREATE TABLE observation_queue (
            observation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            available_at REAL NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            locked_at REAL, worker_id TEXT, last_error TEXT)""")
        db.commit()
        db.close()
        enqueue(self.db, {"fingerprint": "legacy-migration"})
        db = sqlite3.connect(self.db)
        columns = {row[1] for row in db.execute("PRAGMA table_info(observation_queue)")}
        db.close()
        self.assertIn("claim_token", columns)

    def test_expired_lease_cannot_be_renewed_or_acknowledged_before_recovery(self):
        oid = enqueue(self.db, {"fingerprint": "fp-expired-before-recovery"})
        token = claim(self.db)[0]["claim_token"]
        db = sqlite3.connect(self.db)
        db.execute("UPDATE observation_queue SET locked_at=? WHERE observation_id=?", (0, oid))
        db.commit()
        db.close()
        self.assertFalse(renew_claim(self.db, oid, token, lease_seconds=1))
        self.assertFalse(acknowledge(self.db, oid, token, lease_seconds=1))
        self.assertEqual(recover_expired(self.db, lease_seconds=1), 1)

    def test_legacy_ack_without_token_is_rejected_safely(self):
        oid = enqueue(self.db, {"fingerprint": "fp-legacy-ack"})
        claim(self.db)
        self.assertFalse(acknowledge(self.db, oid))


if __name__ == "__main__":
    unittest.main()
