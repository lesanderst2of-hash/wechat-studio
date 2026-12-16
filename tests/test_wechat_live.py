"""The wechat-live gate: every refusal precedes transport construction.

All transports here are the real WechatHTTPS class bound to the memory wire
fixture (tests.wechat_wire_fixture); no test reaches a real socket, DNS, or
WeChat. Profiles and credentials are synthetic declarations, not authorizations.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.helpers import fixture
from tests.wechat_wire_fixture import ADD, COVER, INLINE, LIST, TOKEN, MemoryWechat, memory_wechat
from wechat_studio.adapter import CapabilityUnconfirmed, InvalidPayload, ResultUnknown, UploadFailure
from wechat_studio.cli import main
from wechat_studio.wechat_api import WechatQueryLimit, WechatRetryLimit
from wechat_studio.wechat_connection import CAPABILITIES, connection_profile
from wechat_studio.wechat_live import (_VerifiedProvider, action_capabilities,
                                       build_live_adapter, run_live_action)
from wechat_studio.wechat_tokens import (CredentialAccountMismatch, InvalidCredentials,
                                         WechatCredentials, account_fingerprint)


APP_ID = "MEMORY_ONLY_APP_ID"
APP_SECRET = "MEMORY_ONLY_SECRET"
OTHER_APP_ID = "MEMORY_OTHER_APP_ID"
ACCOUNT = account_fingerprint(APP_ID)
CONFIRMATIONS = ("account_permissions_confirmed", "api_contract_confirmed",
                 "network_access_confirmed", "credential_access_confirmed")


def complete_profile(**changes):
    value = connection_profile()
    value["account_fingerprint"] = ACCOUNT
    for key in CONFIRMATIONS:
        value[key] = True
    value["capabilities"] = {key: True for key in CAPABILITIES}
    value.update(changes)
    return value


class TransportFactorySpy:
    def __init__(self):
        self.calls = []

    def __call__(self, fingerprint):
        self.calls.append(fingerprint)
        raise AssertionError("transport must not be constructed on a refusal path")


class ProviderSpy:
    def __init__(self, credentials=None):
        self.credentials = credentials or WechatCredentials(APP_ID, APP_SECRET)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.credentials


class GateRefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = Path(self.tmp.name) / "live.sqlite3"
        self.factory = TransportFactorySpy()
        self.provider = ProviderSpy()

    def build(self, profile, **kwargs):
        kwargs.setdefault("transport_factory", self.factory)
        return build_live_adapter(self.journal, profile, self.provider, **kwargs)

    def test_missing_opt_in_refuses_before_profile_credentials_or_transport(self):
        with self.assertRaises(CapabilityUnconfirmed):
            self.build(complete_profile())  # allow_live defaults to False
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.factory.calls, [])
        self.assertFalse(self.journal.exists())

    def test_unvalidated_profile_refuses_before_credentials_or_transport(self):
        for profile in ({"version": "future"}, connection_profile()):
            with self.subTest(profile=profile), self.assertRaises(
                    (InvalidPayload, CapabilityUnconfirmed)):
                self.build(profile, allow_live=True,
                           capabilities=action_capabilities("list-drafts"))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.factory.calls, [])

    def test_each_unconfirmed_declaration_refuses(self):
        for key in CONFIRMATIONS:
            profile = complete_profile()
            profile[key] = False
            with self.subTest(key=key), self.assertRaises(CapabilityUnconfirmed):
                self.build(profile, allow_live=True,
                           capabilities=action_capabilities("list-drafts"))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.factory.calls, [])

    def test_unconfirmed_capability_for_the_action_refuses(self):
        profile = complete_profile()
        profile["capabilities"]["draft_list"] = False
        with self.assertRaises(CapabilityUnconfirmed):
            self.build(profile, allow_live=True,
                       capabilities=action_capabilities("list-drafts"))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.factory.calls, [])

    def test_real_account_shape_refuses_draft_paths(self):
        # The verified real profile shape: draft capabilities stay unconfirmed
        # until the controlled live test, so every draft action must refuse.
        profile = complete_profile()
        for key in ("draft_create", "draft_update", "draft_read", "draft_list"):
            profile["capabilities"][key] = False
        for action in ("list-drafts", "get-draft", "create-draft", "update-draft"):
            with self.subTest(action=action), self.assertRaises(CapabilityUnconfirmed):
                self.build(profile, allow_live=True,
                           capabilities=action_capabilities(action))
        self.assertEqual(self.factory.calls, [])

    def test_fingerprint_mismatch_refuses_after_read_before_transport(self):
        provider = ProviderSpy(WechatCredentials(OTHER_APP_ID, APP_SECRET))
        with self.assertRaises(CredentialAccountMismatch):
            build_live_adapter(self.journal, complete_profile(), provider,
                               allow_live=True,
                               capabilities=action_capabilities("list-drafts"),
                               transport_factory=self.factory)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.factory.calls, [])

    def test_non_credential_provider_result_refuses(self):
        provider = ProviderSpy()
        provider.credentials = {"app_id": APP_ID, "app_secret": APP_SECRET}
        with self.assertRaises(InvalidCredentials):
            build_live_adapter(self.journal, complete_profile(), provider,
                               allow_live=True,
                               capabilities=action_capabilities("list-drafts"),
                               transport_factory=self.factory)
        self.assertEqual(self.factory.calls, [])


    def test_non_callable_provider_refuses_before_transport(self):
        with self.assertRaises(InvalidCredentials):
            build_live_adapter(self.journal, complete_profile(), "not-callable",
                               allow_live=True,
                               capabilities=action_capabilities("list-drafts"),
                               transport_factory=self.factory)
        self.assertEqual(self.factory.calls, [])


class RecordingAdapter:
    """Dispatch target that only records; proves refusals precede any call."""

    def __init__(self):
        self.calls = []

    def list_drafts(self, offset, count):
        self.calls.append(("list_drafts", offset, count))
        return {"total_count": 0}

    def get_draft(self, media_id):
        self.calls.append(("get_draft", media_id))
        return {"media_id": media_id}

    def upload_media(self, asset, operation_id):
        self.calls.append(("upload_media", asset, operation_id))
        return {"media_id": "uploaded"}

    def create_draft(self, payload, operation_id):
        self.calls.append(("create_draft", payload, operation_id))
        return {"media_id": "created"}

    def update_draft(self, media_id, payload, operation_id):
        self.calls.append(("update_draft", media_id, payload, operation_id))
        return {"media_id": media_id}


class LiveDispatchTests(unittest.TestCase):
    def test_action_capabilities_are_exact_per_action(self):
        self.assertEqual(action_capabilities("list-drafts"),
                         ("stable_token", "draft_list"))
        self.assertEqual(action_capabilities("get-draft"),
                         ("stable_token", "draft_read"))
        self.assertEqual(action_capabilities("create-draft"),
                         ("stable_token", "draft_create", "draft_read", "draft_list"))
        self.assertEqual(action_capabilities("update-draft"),
                         ("stable_token", "draft_update", "draft_read"))
        self.assertEqual(action_capabilities("upload-media", {"role": "cover"}),
                         ("stable_token", "cover_upload"))
        self.assertEqual(action_capabilities("upload-media", {"role": "inline"}),
                         ("stable_token", "inline_upload"))

    def test_action_capabilities_refuse_unknown_actions_and_roles(self):
        for action, asset in (("publish", None), ("", None), ("mass-send", None),
                              ("upload-media", None), ("upload-media", {}),
                              ("upload-media", {"role": "thumb"}),
                              ("upload-media", "cover")):
            with self.subTest(action=action, asset=asset):
                with self.assertRaises(InvalidPayload):
                    action_capabilities(action, asset)

    def test_run_live_action_dispatches_each_action_exactly_once(self):
        adapter = RecordingAdapter()
        self.assertEqual(run_live_action("list-drafts", adapter, offset=5, count=3),
                         {"total_count": 0})
        self.assertEqual(run_live_action("get-draft", adapter, media_id="draft-1"),
                         {"media_id": "draft-1"})
        asset = {"id": "cover", "role": "cover"}
        self.assertEqual(run_live_action("upload-media", adapter, asset=asset,
                                         operation_id="op-1"), {"media_id": "uploaded"})
        payload = {"title": "t"}
        self.assertEqual(run_live_action("create-draft", adapter, payload=payload,
                                         operation_id="op-2"), {"media_id": "created"})
        self.assertEqual(run_live_action("update-draft", adapter, media_id="draft-1",
                                         payload=payload, operation_id="op-3"),
                         {"media_id": "draft-1"})
        self.assertEqual(adapter.calls, [
            ("list_drafts", 5, 3), ("get_draft", "draft-1"),
            ("upload_media", asset, "op-1"), ("create_draft", payload, "op-2"),
            ("update_draft", "draft-1", payload, "op-3")])

    def test_run_live_action_refuses_missing_arguments_before_the_adapter(self):
        adapter = RecordingAdapter()
        refused = [
            ("get-draft", {}),
            ("upload-media", {"operation_id": "op-1"}),
            ("upload-media", {"asset": {"role": "cover"}}),
            ("create-draft", {"operation_id": "op-2"}),
            ("create-draft", {"payload": {"title": "t"}}),
            ("update-draft", {"payload": {"title": "t"}, "operation_id": "op-3"}),
            ("update-draft", {"media_id": "draft-1", "operation_id": "op-3"}),
            ("update-draft", {"media_id": "draft-1", "payload": {"title": "t"}}),
            ("publish", {"media_id": "draft-1"}),
            ("", {}),
        ]
        for action, kwargs in refused:
            with self.subTest(action=action, kwargs=kwargs):
                with self.assertRaises(InvalidPayload):
                    run_live_action(action, adapter, **kwargs)
        self.assertEqual(adapter.calls, [])

    def test_verified_provider_returns_checked_credentials_then_delegates(self):
        verified = WechatCredentials(APP_ID, APP_SECRET)
        replacement = WechatCredentials(APP_ID, "ROTATED_MEMORY_SECRET")
        calls = []

        def provider():
            calls.append("provider")
            return replacement

        wrapped = _VerifiedProvider(provider, verified)
        self.assertIs(wrapped(), verified)
        self.assertEqual(calls, [])
        self.assertIs(wrapped(), replacement)
        self.assertIs(wrapped(), replacement)
        self.assertEqual(calls, ["provider", "provider"])


class LiveWireTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        article = fixture(self.root)
        self.asset = {**article["assets"][0], "path": str(self.root / "cover.png")}
        self.journal = self.root / "live.sqlite3"
        self.server = MemoryWechat()
        context = memory_wechat(self.server)
        self.wire = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def build(self, profile=None, **kwargs):
        return build_live_adapter(
            kwargs.pop("journal", self.journal), profile or complete_profile(),
            lambda: WechatCredentials(APP_ID, APP_SECRET),
            allow_live=True,
            capabilities=action_capabilities("create-draft"))

    def media_payload(self, adapter):
        cover = adapter.upload_cover(self.asset, "cover")
        inline = adapter.upload_inline_image(
            {**self.asset, "id": "inline", "role": "inline"}, "inline")
        return {"title": "核对结构化输出的文档", "digest": "先定义字段，再核对事实。",
                "content": '<section><p>第一段保留事实与来源。</p>'
                           '<img src="' + inline["url"] + '" alt="自制流程图"></section>',
                "author": "内容作者", "thumb_media_id": cover["media_id"],
                "show_cover_pic": 1, "need_open_comment": 0,
                "only_fans_can_comment": 0, "content_source_url": "https://www.python.org/"}

    def test_full_pass_proceeds_only_through_the_gated_stack(self):
        adapter = self.build()
        self.assertFalse(adapter.simulation)
        self.assertTrue(adapter.transport.allow_network)
        payload = self.media_payload(adapter)
        created = adapter.create_draft(payload, "create")
        self.assertFalse(created["simulation"])
        self.assertEqual(created["receipt_protocol"], "wechat_draft_https_v1")
        self.assertEqual(self.server.count(TOKEN), 1)
        self.assertEqual(self.server.count(COVER), 1)
        self.assertEqual(self.server.count(INLINE), 1)
        self.assertEqual(self.server.count(ADD), 1)
        listed = run_live_action("list-drafts", adapter)
        self.assertEqual(listed["total_count"], 1)
        read = run_live_action("get-draft", adapter, media_id=created["media_id"])
        self.assertEqual(read["payload"], payload)

    def minimal_payload(self, cover_media_id):
        return {"title": "t", "digest": "d", "content": "<p>x</p>", "author": "a",
                "thumb_media_id": cover_media_id, "show_cover_pic": 0,
                "need_open_comment": 0, "only_fans_can_comment": 0,
                "content_source_url": "https://www.python.org/"}

    def test_query_cap_starves_the_second_scan_before_any_write(self):
        adapter = self.build(profile=complete_profile(max_query_requests=1))
        cover = adapter.upload_cover(self.asset, "cover")
        with self.assertRaises(WechatQueryLimit):
            adapter.create_draft(self.minimal_payload(cover["media_id"]), "create")
        self.assertEqual(self.server.count(LIST), 1)
        self.assertEqual(self.server.count(ADD), 0)

    def test_scan_cap_refuses_when_remote_total_exceeds_profile_limit(self):
        adapter = self.build(profile=complete_profile(max_scan_items=1))
        cover = adapter.upload_cover(self.asset, "cover")
        self.server.seed({"title": "one"})
        self.server.seed({"title": "two"})
        with self.assertRaises(ResultUnknown):
            adapter.create_draft(self.minimal_payload(cover["media_id"]), "create")
        self.assertEqual(self.server.count(ADD), 0)

    def test_write_attempt_cap_blocks_a_second_dispatch(self):
        self.server.fault(ADD, "quota")
        adapter = self.build(profile=complete_profile(max_write_attempts=1))
        payload = self.media_payload(adapter)
        with self.assertRaises(UploadFailure):
            adapter.create_draft(payload, "create")
        self.assertEqual(self.server.count(ADD), 1)
        with self.assertRaises(WechatRetryLimit):
            adapter.create_draft(payload, "create")
        self.assertEqual(self.server.count(ADD), 1)


class WechatLiveCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state" / "wechat.sqlite3"
        self.journal = self.root / "journal" / "live.sqlite3"
        self.profile_path = self.root / "connection.json"
        self.credentials_path = self.root / "creds" / "credentials.json"
        self.credentials_path.parent.mkdir(parents=True)
        self.credentials_path.write_text(
            json.dumps({"app_id": APP_ID, "app_secret": APP_SECRET}))
        os.chmod(self.credentials_path, 0o600)

    def write_profile(self, profile):
        self.profile_path.write_text(json.dumps(profile))
        return self.profile_path

    def run_cli(self, argv):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(argv)
        return code, output.getvalue()

    def argv(self, *extra):
        return ["--state", str(self.state), "wechat-live", "list-drafts",
                "--connection", str(self.profile_path),
                "--credentials-file", str(self.credentials_path),
                "--journal", str(self.journal), *extra]

    def test_cli_without_opt_in_refuses_and_creates_nothing(self):
        self.write_profile(complete_profile())
        with mock.patch("socket.socket", side_effect=AssertionError("network forbidden")):
            code, output = self.run_cli(self.argv())
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output), {"error": "live_capability_unconfirmed"})
        self.assertFalse(self.journal.exists())
        self.assertNotIn(APP_SECRET, output)

    def test_cli_draft_capability_off_refuses_before_any_wire_call(self):
        profile = complete_profile()
        profile["capabilities"]["draft_list"] = False
        self.write_profile(profile)
        server = MemoryWechat()
        with memory_wechat(server):
            code, output = self.run_cli(self.argv("--allow-live"))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output), {"error": "live_capability_unconfirmed"})
        self.assertEqual(server.calls, [])
        self.assertFalse(self.journal.exists())

    def test_cli_provider_selection_is_required(self):
        self.write_profile(complete_profile())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(["--state", str(self.state), "wechat-live", "list-drafts",
                         "--allow-live", "--connection", str(self.profile_path),
                         "--journal", str(self.journal)])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue()),
                         {"error": "credential_provider_selection_required"})

    def test_cli_full_pass_lists_seeded_draft_over_memory_wire(self):
        self.write_profile(complete_profile())
        server = MemoryWechat()
        server.seed({"title": "seeded", "digest": "d", "content": "<p>x</p>",
                     "author": "a", "thumb_media_id": "Opaque/Cover-1+==",
                     "show_cover_pic": 0, "need_open_comment": 0,
                     "only_fans_can_comment": 0, "content_source_url": "https://www.python.org/"})
        with memory_wechat(server):
            code, output = self.run_cli(self.argv("--allow-live"))
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertEqual(result["total_count"], 1)
        self.assertEqual(server.count(TOKEN), 1)
        self.assertEqual(server.count(LIST), 1)
        self.assertNotIn(APP_SECRET, output)
        self.assertTrue(self.journal.exists())


if __name__ == "__main__":
    unittest.main()
