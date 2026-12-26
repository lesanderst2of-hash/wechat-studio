"""Workflow.upload_live against the memory wire fixture; never real WeChat.

The wire adapter is assembled through build_live_adapter (the production gate)
with only its transport factory pointed at the memory socket layer, so the
whole path exercises the real HTTPS-shaped stack without any network.
"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests.helpers import NOW, config, fixture
from tests.test_wechat_live_adapter import ACCOUNT, APP_ID, APP_SECRET, profile
from tests.wechat_wire_fixture import ADD, MemoryWechat, memory_wechat
from wechat_studio.adapter import MockWechatAdapter
from wechat_studio.cli import main, parser
from wechat_studio.editorial import CHECKLIST
from wechat_studio.safety import WorkflowError, canonical
from wechat_studio.wechat_api import MockWechatHTTP, WechatAPIAdapter
from wechat_studio.wechat_http import WechatHTTPS
from wechat_studio.wechat_live import build_live_adapter
from wechat_studio.wechat_tokens import WechatCredentials
from wechat_studio.workflow import Workflow

CAPABILITIES = ("stable_token", "cover_upload", "inline_upload",
                "draft_create", "draft_read")


def wire_adapter(journal):
    return build_live_adapter(
        journal, profile(), lambda: WechatCredentials(APP_ID, APP_SECRET),
        allow_live=True, capabilities=CAPABILITIES,
        transport_factory=lambda fingerprint: WechatHTTPS(fingerprint, allow_network=True))


class WorkflowLiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server = MemoryWechat()
        context = memory_wechat(self.server)
        self.wire = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.adapter = wire_adapter(self.root / "https-journal.sqlite3")
        self.w = Workflow(self.root / "state.sqlite3", config(upload_enabled=True),
                          clock=lambda: NOW)
        self.addCleanup(self.w.close)
        self.article = fixture(self.root)
        self.w.prepare(self.article, self.root, self.root / "preview")
        self.w.approve(self.article["id"], "独立审核者", {k: True for k in CHECKLIST})

    def test_upload_live_completes_with_wire_receipt(self):
        row = self.w.upload_live(self.article["id"], self.adapter, confirmed=True)
        self.assertEqual(row["state"], "draft_uploaded", row)
        receipt = row["receipt"]
        self.assertIs(receipt["simulation"], False)
        self.assertEqual(receipt["receipt_protocol"], "wechat_draft_https_v1")
        self.assertEqual(receipt["account_fingerprint"], ACCOUNT)
        self.assertTrue(receipt["readback"]["matched"], receipt)
        self.assertEqual(len(self.server.drafts), 1)
        self.assertEqual(self.server.count(ADD), 1)
        states = [r[0] for r in self.w.store.db.execute(
            "SELECT state FROM wc_operations ORDER BY kind")]
        self.assertEqual(states, ["complete", "complete"])
        draft = self.adapter.get_draft(receipt["media_id"])
        self.assertNotIn("data:image", draft["payload"]["content"])
        self.assertIn("https://mmbiz.qpic.cn/", draft["payload"]["content"])
        # A second confirmed call is a no-op return of the uploaded row.
        again = self.w.upload_live(self.article["id"], self.adapter, confirmed=True)
        self.assertEqual(again["state"], "draft_uploaded")
        self.assertEqual(self.server.count(ADD), 1)

    def test_upload_live_requires_confirmation(self):
        with self.assertRaisesRegex(WorkflowError, "^explicit_upload_confirmation_required$"):
            self.w.upload_live(self.article["id"], self.adapter)
        self.assertEqual(self.server.calls, [])

    def test_upload_live_rejects_non_wire_adapters(self):
        legacy_mock = MockWechatAdapter(self.root / "mock.sqlite3")
        with self.assertRaisesRegex(WorkflowError, "^live_adapter_required$"):
            self.w.upload_live(self.article["id"], legacy_mock, confirmed=True)
        api_mock = WechatAPIAdapter(
            self.root / "api-mock.sqlite3",
            transport=MockWechatHTTP(self.root / "api-mock-server.sqlite3"))
        self.assertIs(api_mock.simulation, True)
        with self.assertRaisesRegex(WorkflowError, "^live_adapter_required$"):
            self.w.upload_live(self.article["id"], api_mock, confirmed=True)
        self.assertEqual(self.server.calls, [])

    def test_upload_live_rejects_stale_approval(self):
        row = self.w.store.get(self.article["id"])
        approval = {**row["approval"], "article_hash": "0" * 64}
        self.w.store.db.execute("UPDATE wc_candidates SET approval=? WHERE id=?",
                                (canonical(approval), self.article["id"]))
        with self.assertRaisesRegex(WorkflowError, "^approval_stale$"):
            self.w.upload_live(self.article["id"], self.adapter, confirmed=True)
        self.assertEqual(self.server.calls, [])


class UploadLiveCliTests(unittest.TestCase):
    def test_upload_parser_live_flags(self):
        args = parser().parse_args(["upload", "some-id"])
        self.assertFalse(args.live)
        self.assertFalse(args.allow_live)
        self.assertFalse(args.prompt)
        self.assertIsNone(args.connection)
        self.assertIsNone(args.credentials_file)
        self.assertIsNone(args.journal)
        args = parser().parse_args([
            "upload", "some-id", "--live", "--allow-live", "--confirm-upload",
            "--connection", "c.json", "--credentials-file", "f.json",
            "--journal", "j.sqlite3"])
        self.assertTrue(args.live)
        self.assertTrue(args.allow_live)
        self.assertTrue(args.confirm_upload)
        self.assertEqual(args.connection, "c.json")
        self.assertEqual(args.credentials_file, "f.json")
        self.assertEqual(args.journal, "j.sqlite3")

    def test_upload_live_without_connection_names_the_missing_input(self):
        # Regression: a missing --connection reached load_json(None) and
        # surfaced as "invalid_path" instead of "wechat_connection_required".
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--state", str(root / "wechat.sqlite3"),
                             "upload", "some-id",
                             "--live", "--allow-live", "--confirm-upload",
                             "--credentials-file", str(root / "credentials.json")],
                            clock=lambda: NOW)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out.getvalue()),
                             {"error": "wechat_connection_required"})

    def test_upload_allow_live_without_live_is_refused(self):
        # --allow-live alone used to fall through to the mock upload, so a
        # caller who consented to a real upload silently got a simulation.
        # daily-drafts and the article commands refuse the same
        # combination; --dry-run keeps its documented ignore-live behavior.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--state", str(root / "wechat.sqlite3"),
                             "upload", "some-id",
                             "--allow-live", "--confirm-upload"],
                            clock=lambda: NOW)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out.getvalue()),
                             {"error": "draft_upload_live_not_authorized"})

    def test_upload_live_cli_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = MemoryWechat()
            with memory_wechat(server):
                state_dir = root / "state"
                state_dir.mkdir()
                article = fixture(root)
                work = Workflow(state_dir / "wechat.sqlite3",
                                config(upload_enabled=True), clock=lambda: NOW)
                work.prepare(article, root, root / "preview")
                work.approve(article["id"], "独立审核者",
                             {k: True for k in CHECKLIST})
                work.close()
                (root / "config.json").write_text(json.dumps(
                    {"upload_enabled": True, "body_min_chars": 20,
                     "body_max_chars": 1500}))
                (root / "connection.json").write_text(json.dumps(profile()))
                credentials = root / "credentials.json"
                credentials.write_text(json.dumps(
                    {"app_id": APP_ID, "app_secret": APP_SECRET}))
                os.chmod(credentials, 0o600)
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--config", str(root / "config.json"),
                                 "--state", str(state_dir / "wechat.sqlite3"),
                                 "upload", article["id"],
                                 "--live", "--allow-live", "--confirm-upload",
                                 "--connection", str(root / "connection.json"),
                                 "--credentials-file", str(credentials)],
                                clock=lambda: NOW)
                self.assertEqual(code, 0, out.getvalue())
                result = json.loads(out.getvalue())
                self.assertEqual(result["state"], "draft_uploaded")
                self.assertIs(result["receipt"]["simulation"], False)
                self.assertEqual(result["receipt"]["receipt_protocol"],
                                 "wechat_draft_https_v1")
                self.assertEqual(len(server.drafts), 1)


if __name__ == "__main__":
    unittest.main()
