import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sssbot import __main__ as cli
from sssbot.queue import enqueue, claim, stats


class QueueCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "queue.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_queue_ack_uses_claim_token(self):
        oid = enqueue(self.db, {"fingerprint": "cli-ack"})
        token = claim(self.db)[0]["claim_token"]
        with patch("sys.argv", ["sssbot", "queue-ack", "--db", self.db,
                                "--observation-id", oid, "--claim-token", token]):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(stats(self.db)["processed"], 1)

    def test_queue_fail_uses_claim_token_and_error(self):
        oid = enqueue(self.db, {"fingerprint": "cli-fail"})
        token = claim(self.db)[0]["claim_token"]
        with patch("sys.argv", ["sssbot", "queue-fail", "--db", self.db,
                                "--observation-id", oid, "--claim-token", token,
                                "--error", "downstream unavailable",
                                "--base-delay-seconds", "0"]):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(stats(self.db)["pending"], 1)


if __name__ == "__main__":
    unittest.main()
