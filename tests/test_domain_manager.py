import tempfile
import unittest
from pathlib import Path

from sssbot.domain_manager import DomainManager, retry_after_seconds, AcquisitionDeferred


class DomainManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "state.sqlite")
        self.manager = DomainManager(self.db, {
            "minimum_interval_seconds": 60,
            "maximum_requests_per_hour": 2,
            "backoff_base_seconds": 10,
            "backoff_max_seconds": 120,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def test_can_request_preflight_is_read_only_and_matches_reserve(self):
        url = "https://preflight.example/feed"
        self.assertEqual(self.manager.can_request(url, now=1000), (True, "permitted"))
        self.manager.reserve(url, now=1000)
        self.manager.release(url)
        allowed, reason = self.manager.can_request(url, now=1020)
        self.assertFalse(allowed)
        self.assertIn("minimum request interval", reason)
        # Preflight must not consume or alter the request reservation.
        self.assertEqual(self.manager.stats()[0]["request_count"], 1)
        self.assertEqual(self.manager.can_request(url, now=1060), (True, "permitted"))

    def test_can_request_respects_restricted_domains_and_hourly_budget(self):
        restricted = "https://preflight-restricted.example/feed"
        self.manager.reserve(restricted, now=1000)
        self.manager.complete(restricted, 403, {}, now=1000)
        allowed, reason = self.manager.can_request(restricted, now=5000)
        self.assertFalse(allowed)
        self.assertIn("access_restricted", reason)

        budget = "https://preflight-budget.example/feed"
        self.manager.reserve(budget, now=1000)
        self.manager.complete(budget, 200, {}, now=1000)
        self.manager.reserve(budget, now=1060)
        self.manager.complete(budget, 200, {}, now=1060)
        allowed, reason = self.manager.can_request(budget, now=1120)
        self.assertFalse(allowed)
        self.assertIn("hourly request budget", reason)

    def test_domain_interval_is_enforced(self):
        url = "https://example.com/feed"
        self.assertEqual(self.manager.reserve(url, now=1000), (True, "permitted"))
        self.manager.release(url)
        allowed, reason = self.manager.reserve(url, now=1020)
        self.assertFalse(allowed)
        self.assertIn("minimum request interval", reason)
        self.assertEqual(self.manager.reserve(url, now=1060), (True, "permitted"))

    def test_minimum_interval_wait_uses_ceiling_to_avoid_early_retry(self):
        url = "https://interval-rounding.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.release(url)
        allowed, reason = self.manager.reserve(url, now=1059.1)
        self.assertFalse(allowed)
        self.assertIn("retry in 1 seconds", reason)

    def test_redirect_reservation_skips_default_interval_but_keeps_hourly_budget(self):
        url = "https://redirect.example/path"
        self.assertEqual(self.manager.reserve(url, now=1000), (True, "permitted"))
        self.manager.complete(url, 302, {"Location": "/new"}, now=1000)
        self.assertEqual(self.manager.reserve_redirect(url, now=1001), (True, "permitted"))
        self.manager.complete(url, 200, {}, now=1001)
        allowed, reason = self.manager.reserve_redirect(url, now=1002)
        self.assertFalse(allowed)
        self.assertIn("hourly request budget", reason)

    def test_redirect_respects_explicit_source_interval(self):
        url = "https://strict-redirect.example/path"
        policy = {"minimum_interval_seconds": 120, "maximum_requests_per_hour": 10}
        self.manager.reserve(url, now=1000, overrides=policy)
        self.manager.complete(url, 302, {"Location": "/new"}, now=1000, overrides=policy)
        allowed, reason = self.manager.reserve_redirect(url, now=1001, overrides=policy)
        self.assertFalse(allowed)
        self.assertIn("minimum request interval", reason)

    def test_hourly_budget_is_enforced(self):
        url = "https://budget.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 200, {}, now=1000)
        self.manager.reserve(url, now=1060)
        self.manager.complete(url, 200, {}, now=1060)
        allowed, reason = self.manager.reserve(url, now=1120)
        self.assertFalse(allowed)
        self.assertIn("hourly request budget", reason)

    def test_403_suspends_domain(self):
        url = "https://restricted.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 403, {}, now=1000)
        allowed, reason = self.manager.reserve(url, now=5000)
        self.assertFalse(allowed)
        self.assertIn("access_restricted", reason)

    def test_429_honours_retry_after(self):
        url = "https://limited.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 429, {"Retry-After": "120"}, now=1000)
        allowed, reason = self.manager.reserve(url, now=1100)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)
        self.assertEqual(self.manager.reserve(url, now=1120), (True, "permitted"))

    def test_server_error_applies_exponential_backoff(self):
        url = "https://server.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 503, {}, now=1000)
        allowed, _ = self.manager.reserve(url, now=1005)
        self.assertFalse(allowed)
        self.assertEqual(self.manager.reserve(url, now=1060), (True, "permitted"))

    def test_retry_after_header_is_case_insensitive(self):
        url = "https://lowercase-retry.example/feed"
        policy = {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10,
                  "backoff_base_seconds": 10, "backoff_max_seconds": 60}
        self.manager.reserve(url, now=1000, overrides=policy)
        self.manager.complete(url, 429, {"retry-after": "30"}, now=1000, overrides=policy)
        allowed, reason = self.manager.reserve(url, now=1020, overrides=policy)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)
        self.assertEqual(self.manager.reserve(url, now=1030, overrides=policy), (True, "permitted"))

    def test_retry_after_parses_delta_and_http_date(self):
        self.assertEqual(retry_after_seconds("15", now=1000), 15)
        self.assertEqual(retry_after_seconds("Thu, 01 Jan 1970 00:18:20 GMT", now=1000), 100)
        self.assertIsNone(retry_after_seconds("not-a-date", now=1000))

    def test_restricted_domain_requires_explicit_permission_to_resume(self):
        url = "https://resume.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 403, {}, now=1000)
        with self.assertRaises(ValueError):
            self.manager.resume("resume.example")
        self.manager.resume("resume.example", permission_confirmed=True)
        self.assertEqual(self.manager.reserve(url, now=1060), (True, "permitted"))

    def test_stats_report_domain_state(self):
        url = "https://stats.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 200, {}, now=1000)
        rows = self.manager.stats()
        self.assertEqual(rows[0]["domain"], "stats.example")
        self.assertEqual(rows[0]["success_count"], 1)

    def test_429_fallback_uses_per_feed_backoff_override(self):
        url = "https://override-429.example/feed"
        policy = {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10,
                  "backoff_base_seconds": 40, "backoff_max_seconds": 80}
        self.manager.reserve(url, now=1000, overrides=policy)
        self.manager.complete(url, 429, {"Retry-After": "invalid"}, now=1000, overrides=policy)
        allowed, reason = self.manager.reserve(url, now=1039, overrides=policy)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)
        self.assertEqual(self.manager.reserve(url, now=1040, overrides=policy), (True, "permitted"))

    def test_server_error_uses_per_feed_backoff_override(self):
        url = "https://override-5xx.example/feed"
        policy = {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10,
                  "backoff_base_seconds": 40, "backoff_max_seconds": 80}
        self.manager.reserve(url, now=1000, overrides=policy)
        self.manager.complete(url, 503, {}, now=1000, overrides=policy)
        allowed, reason = self.manager.reserve(url, now=1039, overrides=policy)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)
        self.assertEqual(self.manager.reserve(url, now=1040, overrides=policy), (True, "permitted"))

    def test_network_failure_uses_per_feed_backoff_override(self):
        url = "https://override-network.example/feed"
        policy = {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 10,
                  "backoff_base_seconds": 40, "backoff_max_seconds": 80}
        self.manager.reserve(url, now=1000, overrides=policy)
        self.manager.fail(url, "connection reset", now=1000, overrides=policy)
        allowed, reason = self.manager.reserve(url, now=1039, overrides=policy)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)
        self.assertEqual(self.manager.reserve(url, now=1040, overrides=policy), (True, "permitted"))


    def test_active_cooldown_exports_and_restores_across_databases(self):
        url = "https://durable.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 429, {"Retry-After": "300"}, now=1000)
        exported = self.manager.export_cooldowns(now=1100)
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["domain"], "durable.example")
        self.assertEqual(exported[0]["cooldown_until"], 1300.0)
        self.assertEqual(exported[0]["reason"], "rate_limited")
        next_run = DomainManager(str(Path(self.tmp.name) / "next-run.sqlite"), self.manager.policy)
        self.assertEqual(next_run.restore_cooldowns(exported, now=1100), 1)
        allowed, reason = next_run.reserve(url, now=1200)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)
        self.assertEqual(next_run.reserve(url, now=1300), (True, "permitted"))

    def test_expired_cooldown_is_not_exported_or_restored(self):
        url = "https://expired.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 429, {"Retry-After": "10"}, now=1000)
        self.assertEqual(self.manager.export_cooldowns(now=1011), [])
        next_run = DomainManager(str(Path(self.tmp.name) / "expired.sqlite"), self.manager.policy)
        self.assertEqual(next_run.restore_cooldowns(
            [{"domain": "expired.example", "cooldown_until": 1010,
              "reason": "rate_limited", "last_status_code": 429}], now=1011), 0)

    def test_malformed_cooldown_state_is_rejected(self):
        next_run = DomainManager(str(Path(self.tmp.name) / "malformed.sqlite"), self.manager.policy)
        invalid_records = [
            [{"domain": "example.com/path", "cooldown_until": 2000, "reason": "rate_limited"}],
            [{"domain": "example.com", "cooldown_until": "later", "reason": "rate_limited"}],
            [{"domain": "example.com", "cooldown_until": 2000, "reason": "access_restricted"}],
        ]
        for records in invalid_records:
            with self.subTest(records=records), self.assertRaises(ValueError):
                next_run.restore_cooldowns(records, now=1000)

    def test_legacy_cooldown_accepts_valid_success_status_as_diagnostic_metadata(self):
        next_run = DomainManager(str(Path(self.tmp.name) / "legacy-success-code.sqlite"), self.manager.policy)
        records = [{
            "domain": "legacy.example",
            "cooldown_until": 2000,
            "reason": "cooling_down",
            "last_status_code": 200,
        }]

        self.assertEqual(next_run.restore_cooldowns(records, now=1000), 1)
        exported = next_run.export_cooldowns(now=1000)
        self.assertEqual(exported[0]["last_status_code"], 200)
        allowed, reason = next_run.reserve("https://legacy.example/feed", now=1500)
        self.assertFalse(allowed)
        self.assertIn("cooldown", reason)

    def test_cooldown_status_code_must_be_a_valid_http_status(self):
        next_run = DomainManager(str(Path(self.tmp.name) / "invalid-status.sqlite"), self.manager.policy)
        for status_code in (99, 600, True, "200"):
            record = [{
                "domain": "invalid-status.example",
                "cooldown_until": 2000,
                "reason": "cooling_down",
                "last_status_code": status_code,
            }]
            with self.subTest(status_code=status_code), self.assertRaises(ValueError):
                next_run.restore_cooldowns(record, now=1000)

    def test_later_existing_cooldown_wins_when_restoring(self):
        url = "https://merge.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 429, {"Retry-After": "500"}, now=1000)
        self.manager.restore_cooldowns(
            [{"domain": "merge.example", "cooldown_until": 1200,
              "reason": "cooling_down", "last_status_code": 503}], now=1100)
        self.assertEqual(self.manager.export_cooldowns(now=1100)[0]["cooldown_until"], 1500.0)


    def test_hourly_request_budget_survives_fresh_database(self):
        url = "https://durable-budget.example/feed"
        self.manager.reserve(url, now=1000)
        self.manager.complete(url, 200, {}, now=1000)
        self.manager.reserve(url, now=1060)
        self.manager.complete(url, 200, {}, now=1060)
        exported = self.manager.export_request_budget(now=1100)
        self.assertEqual(exported, [{
            "domain": "durable-budget.example",
            "last_request_at": 1060.0,
            "request_started_at": [1000.0, 1060.0],
        }])
        next_run = DomainManager(str(Path(self.tmp.name) / "budget-next-run.sqlite"), self.manager.policy)
        self.assertEqual(next_run.restore_request_budget(exported, now=1100), 2)
        allowed, reason = next_run.reserve(url, now=1120)
        self.assertFalse(allowed)
        self.assertIn("hourly request budget", reason)
        self.assertEqual(next_run.reserve(url, now=4600), (True, "permitted"))

    def test_request_budget_restores_minimum_interval_across_runs(self):
        url = "https://interval-durable.example/feed"
        self.manager.reserve(url, now=1000)
        state = self.manager.export_request_budget(now=1001)
        next_run = DomainManager(str(Path(self.tmp.name) / "interval-next.sqlite"), self.manager.policy)
        next_run.restore_request_budget(state, now=1001)
        allowed, reason = next_run.reserve(url, now=1050)
        self.assertFalse(allowed)
        self.assertIn("minimum request interval", reason)
        self.assertEqual(next_run.reserve(url, now=1060), (True, "permitted"))

    def test_request_budget_restore_deduplicates_existing_events(self):
        url = "https://dedupe-budget.example/feed"
        self.manager.reserve(url, now=1000)
        state = self.manager.export_request_budget(now=1001)
        self.assertEqual(self.manager.restore_request_budget(state, now=1001), 0)
        self.assertEqual(self.manager.export_request_budget(now=1001)[0]["request_started_at"], [1000.0])

    def test_request_budget_expired_events_are_not_exported_or_restored(self):
        url = "https://old-budget.example/feed"
        self.manager.reserve(url, now=1000)
        exported = self.manager.export_request_budget(now=4601)
        self.assertEqual(exported[0]["request_started_at"], [])
        next_run = DomainManager(str(Path(self.tmp.name) / "old-budget.sqlite"), self.manager.policy)
        self.assertEqual(next_run.restore_request_budget(exported, now=4601), 0)

    def test_malformed_request_budget_state_is_rejected(self):
        next_run = DomainManager(str(Path(self.tmp.name) / "bad-budget.sqlite"), self.manager.policy)
        invalid = [
            [{"domain": "example.com/path", "last_request_at": None, "request_started_at": []}],
            [{"domain": "example.com", "last_request_at": "yesterday", "request_started_at": []}],
            [{"domain": "example.com", "last_request_at": None, "request_started_at": [float("nan")]}],
            [{"domain": "example.com", "last_request_at": None, "request_started_at": "not-a-list"}],
        ]
        for records in invalid:
            with self.subTest(records=records), self.assertRaises(ValueError):
                next_run.restore_request_budget(records, now=1000)



    def test_request_budget_preserves_multiple_redirect_events_at_same_timestamp(self):
        url = "https://same-second-budget.example/feed"
        policy = {"minimum_interval_seconds": 0, "maximum_requests_per_hour": 2}
        self.manager.reserve(url, now=1000, overrides=policy)
        self.manager.complete(url, 302, {"Location": "/next"}, now=1000, overrides=policy)
        self.manager.reserve_redirect(url, now=1000, overrides=policy)
        exported = self.manager.export_request_budget(now=1001)
        self.assertEqual(exported[0]["request_started_at"], [1000.0, 1000.0])
        next_run = DomainManager(str(Path(self.tmp.name) / "same-second-next.sqlite"), policy)
        self.assertEqual(next_run.restore_request_budget(exported, now=1001), 2)
        allowed, reason = next_run.reserve(url, now=1002, overrides=policy)
        self.assertFalse(allowed)
        self.assertIn("hourly request budget", reason)



if __name__ == "__main__":
    unittest.main()
