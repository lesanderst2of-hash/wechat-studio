"""Credential providers stay local: strict files, hidden prompts, no leaks."""

import contextlib
import io
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from wechat_studio import credentials as credentials_module
from wechat_studio.cli import main
from wechat_studio.credentials import (CredentialFileRejected, FileCredentialProvider,
                                       PromptCredentialProvider, connect_account)
from wechat_studio.wechat_connection import connection_profile
from wechat_studio.wechat_tokens import (InvalidCredentials, TokenManager,
                                         WechatCredentials, account_fingerprint)

APP_ID = "FAKE_APP_ID_FOR_TESTS"
APP_SECRET = "FAKE_APP_SECRET_FOR_TESTS"
OTHER_APP_ID = "FAKE_OTHER_APP_ID"
TOKEN = "FAKE_ACCESS_TOKEN"


class FakeTransport:
    def __init__(self, app_id=APP_ID):
        self.account_fingerprint = account_fingerprint(app_id)
        self.calls = []

    def check_access(self):
        return True

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return {"access_token": TOKEN, "expires_in": 7200}


def write_credentials_file(root, name="credentials.json", mode=0o600, document=None):
    path = Path(root) / name
    path.write_text(json.dumps(document or {"app_id": APP_ID, "app_secret": APP_SECRET}))
    os.chmod(path, mode)
    return path


def profile_for(app_id=APP_ID):
    profile = connection_profile()
    profile["account_fingerprint"] = account_fingerprint(app_id)
    return profile


class FileCredentialProviderTests(unittest.TestCase):
    def test_happy_path_returns_protocol_credentials(self):
        with tempfile.TemporaryDirectory() as root:
            provider = FileCredentialProvider(write_credentials_file(root))
            result = provider()
            self.assertIsInstance(result, WechatCredentials)
            self.assertEqual(result.app_id, APP_ID)
            self.assertEqual(result.app_secret, APP_SECRET)

    def test_provider_satisfies_token_manager_protocol(self):
        with tempfile.TemporaryDirectory() as root:
            provider = FileCredentialProvider(write_credentials_file(root))
            manager = TokenManager(FakeTransport(), provider, allow_credentials=True)
            self.assertEqual(manager.get_token(), TOKEN)
            self.assertEqual(manager.status()["credential_reads"], 1)

    def test_repr_hides_path_and_values(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_credentials_file(root)
            text = repr(FileCredentialProvider(path))
            self.assertNotIn(APP_SECRET, text)
            self.assertNotIn(str(path), text)

    def test_symlink_file_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            target = write_credentials_file(root, "real.json")
            link = Path(root) / "link.json"
            link.symlink_to(target)
            with self.assertRaises(CredentialFileRejected):
                FileCredentialProvider(link)()

    def test_loose_permissions_are_refused(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_credentials_file(root, mode=0o640)
            with self.assertRaises(CredentialFileRejected):
                FileCredentialProvider(path)()

    def test_missing_file_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(CredentialFileRejected):
                FileCredentialProvider(Path(root) / "absent.json")()

    def test_path_inside_repository_is_refused(self):
        repo_root = Path(credentials_module.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=repo_root) as root:
            path = write_credentials_file(root)
            with self.assertRaises(CredentialFileRejected):
                FileCredentialProvider(path)()

    def test_path_inside_forbidden_root_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_credentials_file(root)
            provider = FileCredentialProvider(path, forbidden_roots=(root,))
            with self.assertRaises(CredentialFileRejected):
                provider()

    def test_schema_is_strict(self):
        documents = ({"app_id": APP_ID},
                     {"app_id": APP_ID, "app_secret": APP_SECRET, "extra": 1},
                     {"app_id": APP_ID, "app_secret": APP_SECRET, "token": "x"},
                     ["app_id", "app_secret"])
        with tempfile.TemporaryDirectory() as root:
            for index, document in enumerate(documents):
                path = write_credentials_file(root, f"bad{index}.json", document=document)
                with self.subTest(document=document), self.assertRaises(CredentialFileRejected):
                    FileCredentialProvider(path)()

    def test_non_json_is_refused_without_echoing_content(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "credentials.json"
            path.write_text("not json " + APP_SECRET)
            os.chmod(path, 0o600)
            with self.assertRaises(CredentialFileRejected) as raised:
                FileCredentialProvider(path)()
            self.assertNotIn(APP_SECRET, str(raised.exception))

    def test_invalid_values_raise_invalid_credentials(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_credentials_file(
                root, document={"app_id": APP_ID, "app_secret": "has space"})
            with self.assertRaises(InvalidCredentials):
                FileCredentialProvider(path)()


class PromptCredentialProviderTests(unittest.TestCase):
    def test_prompt_uses_hidden_input(self):
        with mock.patch("wechat_studio.credentials.getpass.getpass",
                        side_effect=[APP_ID, APP_SECRET]) as prompt:
            result = PromptCredentialProvider()()
        self.assertEqual(prompt.call_count, 2)
        self.assertEqual(result.app_id, APP_ID)
        self.assertEqual(result.app_secret, APP_SECRET)

    def test_prompt_rejects_invalid_values(self):
        with mock.patch("wechat_studio.credentials.getpass.getpass",
                        side_effect=["", APP_SECRET]):
            with self.assertRaises(InvalidCredentials):
                PromptCredentialProvider()()


class FingerprintTests(unittest.TestCase):
    def test_format_and_value_match_token_module(self):
        fingerprint = credentials_module.account_fingerprint(APP_ID)
        self.assertEqual(fingerprint, account_fingerprint(APP_ID))
        self.assertIsNotNone(re.fullmatch(r"wechat-account-[a-f0-9]{64}", fingerprint))
        self.assertNotIn(APP_ID, fingerprint)


class ConnectAccountTests(unittest.TestCase):
    def test_match_reports_connected_without_enabling_runtime(self):
        provider = mock.Mock(return_value=WechatCredentials(APP_ID, APP_SECRET))
        status = connect_account(profile_for(), provider, provider_kind="file")
        self.assertTrue(status["provider_connected"])
        self.assertTrue(status["credentials_read"])
        self.assertTrue(status["fingerprint_match"])
        self.assertEqual(status["network_calls"], 0)
        self.assertEqual(status["state_mutations"], 0)
        self.assertFalse(status["runtime_enabled"])
        self.assertFalse(status["ready_for_real_drafts"])
        self.assertNotIn("secure_credential_provider_and_network_gates_not_connected_to_cli",
                         status["blockers"])
        self.assertIn("current_official_contract_and_account_acceptance_not_verified",
                      status["blockers"])
        self.assertNotIn("network_gates_not_connected_to_cli", status["blockers"])
        self.assertNotIn(APP_SECRET, json.dumps(status))
        self.assertNotIn(APP_ID, json.dumps(status))

    def test_mismatch_is_blocked_and_reported(self):
        provider = mock.Mock(return_value=WechatCredentials(OTHER_APP_ID, APP_SECRET))
        status = connect_account(profile_for(), provider, provider_kind="file")
        self.assertTrue(status["credentials_read"])
        self.assertFalse(status["fingerprint_match"])
        self.assertIn("wechat_credential_account_mismatch", status["blockers"])
        self.assertNotIn(OTHER_APP_ID, json.dumps(status))

    def test_profile_without_account_never_reads_credentials(self):
        provider = mock.Mock(side_effect=AssertionError("must not read credentials"))
        status = connect_account(connection_profile(), provider, provider_kind="file")
        self.assertFalse(status["credentials_read"])
        self.assertFalse(status["provider_connected"])
        self.assertIn("account_identity_confirmation", status["blockers"])
        provider.assert_not_called()


class WechatConnectCliTests(unittest.TestCase):
    def run_cli(self, argv):
        with mock.patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(argv)
        return code, output.getvalue()

    def write_profile(self, root, app_id=APP_ID):
        path = Path(root) / "connection.json"
        path.write_text(json.dumps(profile_for(app_id)))
        return path

    def test_file_provider_match_exits_zero_and_hides_secrets(self):
        with tempfile.TemporaryDirectory() as root:
            credentials = write_credentials_file(root)
            profile = self.write_profile(root)
            state = Path(root) / "state" / "wechat.sqlite3"
            code, output = self.run_cli(
                ["--state", str(state), "wechat-connect", "--connection", str(profile),
                 "--credentials-file", str(credentials)])
            self.assertEqual(code, 0)
            result = json.loads(output)
            self.assertTrue(result["fingerprint_match"])
            self.assertTrue(result["credentials_read"])
            self.assertEqual(result["network_calls"], 0)
            self.assertNotIn(APP_SECRET, output)
            self.assertNotIn(APP_ID, output)
            self.assertFalse(state.parent.exists())

    def test_mismatch_exits_blocked(self):
        with tempfile.TemporaryDirectory() as root:
            credentials = write_credentials_file(
                root, document={"app_id": OTHER_APP_ID, "app_secret": APP_SECRET})
            profile = self.write_profile(root)
            code, output = self.run_cli(
                ["wechat-connect", "--connection", str(profile),
                 "--credentials-file", str(credentials)])
            self.assertEqual(code, 3)
            self.assertFalse(json.loads(output)["fingerprint_match"])
            self.assertNotIn(APP_SECRET, output)

    def test_missing_profile_account_exits_blocked_without_reading(self):
        with tempfile.TemporaryDirectory() as root:
            credentials = write_credentials_file(root)
            profile = Path(root) / "connection.json"
            profile.write_text(json.dumps(connection_profile()))
            code, output = self.run_cli(
                ["wechat-connect", "--connection", str(profile),
                 "--credentials-file", str(credentials)])
            self.assertEqual(code, 3)
            self.assertFalse(json.loads(output)["credentials_read"])

    def test_loose_credential_file_exits_two_without_secret(self):
        with tempfile.TemporaryDirectory() as root:
            credentials = write_credentials_file(root, mode=0o644)
            profile = self.write_profile(root)
            code, output = self.run_cli(
                ["wechat-connect", "--connection", str(profile),
                 "--credentials-file", str(credentials)])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output), {"error": "wechat_credential_file_rejected"})
            self.assertNotIn(APP_SECRET, output)

    def test_credentials_inside_state_directory_are_refused(self):
        with tempfile.TemporaryDirectory() as root:
            state_dir = Path(root) / "state"
            state_dir.mkdir()
            credentials = write_credentials_file(state_dir)
            profile = self.write_profile(root)
            code, output = self.run_cli(
                ["--state", str(state_dir / "wechat.sqlite3"), "wechat-connect",
                 "--connection", str(profile), "--credentials-file", str(credentials)])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output), {"error": "wechat_credential_file_rejected"})

    def test_provider_selection_is_required_and_exclusive(self):
        with tempfile.TemporaryDirectory() as root:
            credentials = write_credentials_file(root)
            profile = self.write_profile(root)
            for argv in (["wechat-connect", "--connection", str(profile)],
                         ["wechat-connect", "--connection", str(profile),
                          "--credentials-file", str(credentials), "--prompt"]):
                with self.subTest(argv=argv):
                    code, output = self.run_cli(argv)
                    self.assertEqual(code, 2)
                    self.assertEqual(json.loads(output),
                                     {"error": "credential_provider_selection_required"})

    def test_prompt_provider_match_exits_zero(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.write_profile(root)
            with mock.patch("wechat_studio.credentials.getpass.getpass",
                            side_effect=[APP_ID, APP_SECRET]):
                code, output = self.run_cli(
                    ["wechat-connect", "--connection", str(profile), "--prompt"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output)["provider"], "prompt")
            self.assertNotIn(APP_SECRET, output)


if __name__ == "__main__":
    unittest.main()
