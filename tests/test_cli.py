import json
import os
import tempfile
import unittest
from pathlib import Path

from cursor_usage_status.cli import (
    extract_usage_buckets,
    normalize_cookie_input,
    normalized_summary,
    redact_json,
    save_config,
)


class CookieTests(unittest.TestCase):
    def test_token_becomes_cookie(self):
        self.assertEqual(
            normalize_cookie_input("abc::def"),
            "WorkosCursorSessionToken=abc::def",
        )

    def test_full_cookie_keeps_workos_only(self):
        self.assertEqual(
            normalize_cookie_input("foo=bar; WorkosCursorSessionToken=abc::def; baz=qux"),
            "WorkosCursorSessionToken=abc::def",
        )

    def test_cookie_header_prefix(self):
        self.assertEqual(
            normalize_cookie_input("Cookie: WorkosCursorSessionToken=abc"),
            "WorkosCursorSessionToken=abc",
        )


class SummaryTests(unittest.TestCase):
    def sample(self):
        return {
            "membershipType": "pro",
            "billingCycleStart": "2026-06-01T00:00:00.000Z",
            "billingCycleEnd": "2026-07-01T00:00:00.000Z",
            "individualUsage": {
                "plan": {
                    "used": 2000,
                    "limit": 2000,
                    "remaining": 0,
                    "enabled": True,
                    "totalPercentUsed": 25.482051282051284,
                    "autoPercentUsed": 33.126666666666665,
                    "apiPercentUsed": 0,
                },
                "onDemand": {"enabled": True, "used": 0},
            },
            "autoModelSelectedDisplayMessage": "You've used 24% of your included total usage",
        }

    def test_extract_known_buckets(self):
        buckets = extract_usage_buckets(self.sample())
        by_label = {bucket.label: bucket for bucket in buckets}
        self.assertAlmostEqual(by_label["Included total"].percent, 25.482051282051284)
        self.assertAlmostEqual(by_label["Auto + Composer"].percent, 33.126666666666665)
        self.assertEqual(by_label["API"].percent, 0)

    def test_normalized_summary(self):
        summary = normalized_summary(self.sample())
        self.assertEqual(summary["membershipType"], "pro")
        self.assertEqual(len(summary["messages"]), 1)
        self.assertTrue(any(b["label"] == "Included total" for b in summary["buckets"]))

    def test_fraction_percent(self):
        buckets = extract_usage_buckets({"foo": {"percentage": 0.24}})
        self.assertEqual(buckets[0].percent, 24)


class RedactionTests(unittest.TestCase):
    def test_redacts_sensitive_keys(self):
        redacted = redact_json(
            {
                "userEmail": "a@example.com",
                "namedModelSelectedDisplayMessage": "You've used 0% of API usage",
                "safe": {"used": 1},
            }
        )
        self.assertEqual(redacted["userEmail"], "[redacted]")
        self.assertEqual(redacted["namedModelSelectedDisplayMessage"], "You've used 0% of API usage")
        self.assertEqual(redacted["safe"]["used"], 1)


class ConfigTests(unittest.TestCase):
    def test_save_config_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(path, {"cookie": "WorkosCursorSessionToken=abc"})
            self.assertEqual(json.loads(path.read_text())["cookie"], "WorkosCursorSessionToken=abc")
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
