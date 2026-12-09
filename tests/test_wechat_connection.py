"""Connection declarations never authorize or start account IO."""

import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wechat_studio.adapter import CapabilityUnconfirmed, InvalidPayload
from wechat_studio.cli import main
from wechat_studio.safety import WorkflowError
from wechat_studio.wechat_connection import (CAPABILITIES, connection_plan,
                                             connection_profile, require_capabilities)


class ConnectionDeclarationTests(unittest.TestCase):
    def complete(self):
        value = connection_profile()
        value["account_fingerprint"] = "wechat-account-" + "a" * 64
        for key in ("account_permissions_confirmed", "api_contract_confirmed",
                    "network_access_confirmed", "credential_access_confirmed"):
            value[key] = True
        value["capabilities"] = {key: True for key in CAPABILITIES}
        return value

    def test_defaults_are_closed_and_profile_changes_do_not_enable_other_instances(self):
        first = connection_profile()
        first["capabilities"]["draft_create"] = True
        second = connection_profile()
        self.assertFalse(second["capabilities"]["draft_create"])
        self.assertFalse(second["network_access_confirmed"])
        self.assertIsNone(second["account_fingerprint"])
        with self.assertRaises(CapabilityUnconfirmed):
            require_capabilities(second, "draft_create")

    def test_mutating_original_declaration_does_not_change_validated_profile(self):
        declaration = self.complete()
        profile = connection_profile(declaration)
        declaration["capabilities"]["draft_read"] = False
        self.assertTrue(profile["capabilities"]["draft_read"])

    def test_every_access_confirmation_and_requested_permission_is_required(self):
        complete = self.complete()
        require_capabilities(complete, "draft_create", "draft_read")
        for key in ("account_permissions_confirmed", "api_contract_confirmed",
                    "network_access_confirmed", "credential_access_confirmed"):
            profile = {**complete, key: False}
            with self.subTest(key=key), self.assertRaises(CapabilityUnconfirmed):
                require_capabilities(profile, "draft_create")
        for capability in ("draft_read", "publish", "mass_send"):
            profile = copy.deepcopy(complete)
            if capability == "draft_read":
                profile["capabilities"][capability] = False
            with self.subTest(capability=capability), self.assertRaises(CapabilityUnconfirmed):
                require_capabilities(profile, "draft_create", capability)

    def test_declarations_cannot_accept_secrets_or_unknown_switches(self):
        for changes in ({"app_secret": "PRIVATE_SYNTHETIC_VALUE"},
                        {"access_token": "PRIVATE_SYNTHETIC_VALUE"},
                        {"public_publish": True}, {"allow_network": True}):
            with self.subTest(keys=list(changes)), self.assertRaises((InvalidPayload, WorkflowError)):
                connection_profile(changes)

    def test_invalid_account_flags_and_limits_are_refused(self):
        bad = ({"account_fingerprint": "raw-account-id"}, {"version": "future-version"},
               {"network_access_confirmed": 1}, {"capabilities": {"draft_create": True}},
               {"max_write_attempts": True}, {"max_write_attempts": 11},
               {"max_write_attempts": 0}, {"max_query_requests": 251},
               {"max_scan_items": 2001}, {"max_scan_items": -1})
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(InvalidPayload):
                connection_profile(changes)
        with self.assertRaises(CapabilityUnconfirmed):
            connection_profile(require_account=True)

    def test_complete_configuration_still_reports_runtime_and_acceptance_blocked(self):
        with patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                patch("wechat_studio.wechat_tokens.TokenManager.get_token",
                      side_effect=AssertionError("credential access forbidden")):
            result = connection_plan(self.complete())
        self.assertTrue(result["configuration_complete"])
        self.assertFalse(result["runtime_enabled"])
        self.assertFalse(result["ready_for_real_drafts"])
        # The CLI gate wiring exists (wechat_live.build_live_adapter), so the
        # only standing blocker is the still-unverified official contract.
        self.assertEqual(result["blockers"],
                         ["current_official_contract_and_account_acceptance_not_verified"])
        self.assertEqual(result["network_calls"], 0)
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["state_mutations"], 0)
        self.assertEqual(result["real_uploads"], 0)
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["mass_sends"], 0)

    def test_cli_plan_never_constructs_workflow_or_creates_state(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "missing" / "state.sqlite3"
            with patch("wechat_studio.cli.Workflow", side_effect=AssertionError("state forbidden")), \
                    patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(["--state", str(state), "wechat-plan"])
            result = json.loads(output.getvalue())
            self.assertEqual(code, 3)
            self.assertFalse(result["configuration_complete"])
            self.assertFalse(state.parent.exists())

    def test_cli_complete_plan_exports_only_summary_and_remains_blocked(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "connection.json", Path(root) / "plan.json"
            source.write_text(json.dumps(self.complete()))
            with patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(["wechat-plan", "--connection", str(source), "--output", str(target)])
            result = json.loads(output.getvalue())
            self.assertEqual(code, 3)
            self.assertEqual(json.loads(target.read_text()), result)
            self.assertNotIn(self.complete()["account_fingerprint"], output.getvalue())
            self.assertFalse(result["ready_for_real_drafts"])

    def test_cli_bad_profile_returns_safe_error_without_secret_or_output_file(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "bad.json", Path(root) / "plan.json"
            source.write_text(json.dumps({"app_secret": "DO_NOT_ECHO_SYNTHETIC_SECRET"}))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(["wechat-plan", "--connection", str(source), "--output", str(target)])
            self.assertEqual(code, 2)
            self.assertNotIn("DO_NOT_ECHO_SYNTHETIC_SECRET", output.getvalue())
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
