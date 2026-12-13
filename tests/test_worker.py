import tempfile
import threading
import time
import unittest
from pathlib import Path

from sssbot.queue import enqueue, stats
from sssbot.worker import process_batch, load_handler, run_worker


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "worker.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_handler_success_acknowledges(self):
        enqueue(self.db, {"fingerprint": "worker-success", "value": 2})
        seen = []
        result = process_batch(self.db, lambda p: seen.append(p["value"]), worker_id="test")
        self.assertEqual(result["processed"], 1)
        self.assertEqual(seen, [2])
        self.assertEqual(stats(self.db)["processed"], 1)

    def test_handler_error_retries(self):
        enqueue(self.db, {"fingerprint": "worker-error"})
        result = process_batch(self.db, lambda p: (_ for _ in ()).throw(RuntimeError("oops")), worker_id="test", base_delay_seconds=0)
        self.assertEqual(result["retry"], 1)
        self.assertEqual(stats(self.db)["pending"], 1)

    def test_heartbeat_keeps_slow_handler_claim_alive(self):
        enqueue(self.db, {"fingerprint": "worker-slow"})
        def slow_handler(_payload):
            time.sleep(1.3)
        result = process_batch(
            self.db, slow_handler, worker_id="test", lease_seconds=1,
        )
        self.assertEqual(result["processed"], 1)
        self.assertEqual(stats(self.db)["processed"], 1)

    def test_import_handler(self):
        self.assertTrue(callable(load_handler("sssbot.worker:process_batch")))

    def test_batch_does_not_preclaim_items_that_wait(self):
        from sssbot.queue import recover_expired
        enqueue(self.db, {"fingerprint": "worker-batch-one"})
        enqueue(self.db, {"fingerprint": "worker-batch-two"})
        started = threading.Event()
        release = threading.Event()
        outcome = {}

        def slow_handler(_payload):
            if not started.is_set():
                started.set()
                release.wait(timeout=5)
            else:
                time.sleep(0.05)

        def run():
            outcome.update(process_batch(
                self.db, slow_handler, worker_id="test", batch_size=2, lease_seconds=1,
            ))

        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(started.wait(timeout=2))
        time.sleep(1.1)
        self.assertEqual(stats(self.db)["processing"], 1)
        self.assertEqual(stats(self.db)["pending"], 1)
        self.assertEqual(recover_expired(self.db, lease_seconds=1), 0)
        release.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome["processed"], 2)

    def test_heartbeat_loss_is_not_reported_as_success(self):
        from unittest.mock import patch
        enqueue(self.db, {"fingerprint": "worker-lost-lease"})
        with patch("sssbot.worker.renew_claim", return_value=False):
            result = process_batch(
                self.db, lambda _payload: time.sleep(0.4),
                worker_id="test", lease_seconds=1,
            )
        self.assertEqual(result["processed"], 0)
        self.assertEqual(result["retry"], 1)

    def test_one_shot_worker_returns_nonzero_when_handler_fails(self):
        enqueue(self.db, {"fingerprint": "worker-once-failure"})
        result = run_worker(
            self.db,
            lambda _payload: (_ for _ in ()).throw(RuntimeError("failure")),
            once=True,
            base_delay_seconds=0,
        )
        self.assertEqual(result, 1)

    def test_one_shot_worker_returns_zero_when_queue_is_processed(self):
        enqueue(self.db, {"fingerprint": "worker-once-success"})
        result = run_worker(self.db, lambda _payload: None, once=True)
        self.assertEqual(result, 0)


if __name__ == "__main__":
    unittest.main()
