"""Configuration boundaries: every refusal is a fixed WorkflowError code."""

import unittest

from wechat_studio.config import settings
from wechat_studio.safety import WorkflowError


class SettingsTests(unittest.TestCase):
    def test_defaults_are_mock_and_isolated_between_calls(self):
        first = settings()
        self.assertEqual(first["mode"], "mock")
        self.assertFalse(first["schedule_enabled"])
        self.assertFalse(first["paid_model_enabled"])
        first["categories"]["ai_tools"] = 0.9
        first["budget"]["daily_usd"] = 99
        second = settings()
        self.assertEqual(second["categories"]["ai_tools"], 0.5)
        self.assertEqual(second["budget"]["daily_usd"], 1.5)

    def test_malformed_timezone_keys_report_invalid_timezone(self):
        # ZoneInfo raises ValueError for keys that are not normalized relative
        # paths; those must surface as invalid_timezone, not leak bare.
        for value in ("..", "/etc/passwd", "", "Not/AZone", 123, None):
            with self.subTest(timezone=value):
                with self.assertRaises(WorkflowError) as caught:
                    settings(overrides={"timezone": value})
                self.assertEqual(caught.exception.code, "invalid_timezone")

    def test_unknown_keys_and_non_bool_switches_are_refused(self):
        for overrides in ({"unknown_switch": True},
                          {"budget": {"unknown": 1}},
                          {"schedule_enabled": 1},
                          {"draft_only_auto_approve": "yes"}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkflowError) as caught:
                    settings(overrides=overrides)
                self.assertEqual(caught.exception.code, "invalid_config")

    def test_live_capabilities_stay_unconfirmed_by_default(self):
        for overrides in ({"mode": "live"}, {"schedule_enabled": True},
                          {"paid_model_enabled": True}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkflowError) as caught:
                    settings(overrides=overrides)
                self.assertEqual(caught.exception.code, "live_capability_unconfirmed")
        confirmed = settings(overrides={"paid_model_enabled": True},
                             allow_paid_models=True)
        self.assertTrue(confirmed["paid_model_enabled"])

    def test_reviewer_and_alert_command_validation(self):
        for overrides in ({"draft_auto_reviewer": "  "},
                          {"draft_auto_reviewer": "line\nbreak"},
                          {"draft_auto_reviewer": "x" * 33},
                          {"alert_command": ["relative/tool"]},
                          {"alert_command": ["/bin/true", 1]},
                          {"alert_command": []}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkflowError) as caught:
                    settings(overrides=overrides)
                self.assertEqual(caught.exception.code, "invalid_config")
        cfg = settings(overrides={"draft_auto_reviewer": "  审核员  ",
                                  "alert_command": ["/bin/true"]})
        self.assertEqual(cfg["draft_auto_reviewer"], "审核员")

    def test_numeric_ranges_reject_bools_and_inverted_body_limits(self):
        for overrides in ({"daily_candidate_limit": True},
                          {"daily_candidate_limit": 21},
                          {"body_min_chars": 2000, "body_max_chars": 1000},
                          {"budget": {"max_attempts": 0}},
                          {"feedback_min_samples": 19}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkflowError) as caught:
                    settings(overrides=overrides)
                self.assertEqual(caught.exception.code, "invalid_config")

    def test_categories_must_sum_to_one_and_domains_stay_bare(self):
        with self.assertRaises(WorkflowError) as caught:
            settings(overrides={"categories": {"ai_tools": 0.5,
                                               "product_updates": 0.3,
                                               "project_intro": 0.1}})
        self.assertEqual(caught.exception.code, "invalid_categories")
        with self.assertRaises(WorkflowError) as caught:
            settings(overrides={"categories": "not-a-dict"})
        self.assertEqual(caught.exception.code, "invalid_categories")
        with self.assertRaises(WorkflowError) as caught:
            settings(overrides={"budget": "not-a-dict"})
        self.assertEqual(caught.exception.code, "invalid_config")
        for domains in (["example.com/path"], [""], "example.com"):
            with self.subTest(domains=domains):
                with self.assertRaises(WorkflowError) as caught:
                    settings(overrides={"source_allowed_domains": domains})
                self.assertEqual(caught.exception.code, "invalid_config")

    def test_unknown_draft_backend_is_refused(self):
        with self.assertRaises(WorkflowError) as caught:
            settings(overrides={"draft_backend": "real_wechat"})
        self.assertEqual(caught.exception.code, "draft_backend_unavailable")


if __name__ == "__main__":
    unittest.main()
