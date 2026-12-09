"""All adapter checks are offline simulations; no WeChat account is contacted."""

import copy
import json
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from wechat_studio.adapter import (AdapterError, CapabilityUnconfirmed, DraftNotFound,
                                   IdempotencyConflict, InvalidPayload, MockWechatAdapter,
                                   ResultUnknown, TokenExpired, UploadFailure, make_adapter)


def draft():
    return {"title": "如何核对 AI 产品更新", "digest": "读原始文档，保留可核实的事实。",
            "content": '<section style="font-size:16px;color:#222"><p>公开资料</p>'
                       '<a href="https://www.python.org/">来源</a></section>',
            "thumb_media_id": "mock-cover", "author": "编辑组", "show_cover_pic": 1,
            "need_open_comment": 0, "only_fans_can_comment": 0,
            "content_source_url": "https://www.python.org/"}


class MockAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "mock.sqlite3"
        self.adapter = MockWechatAdapter(self.path)
        self.asset = {"id": "cover", "path": "/private/local/cover.svg", "role": "cover",
                      "sha256": "a" * 64, "rights": {"kind": "self_created",
                      "platforms": ["wechat"], "basis": "Created for this article"}}

    def count(self, table):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT count(*) FROM " + table).fetchone()[0]

    def test_media_and_draft_are_persistent_and_idempotent_after_restart(self):
        media = self.adapter.upload_media(self.asset, "media1")
        self.assertTrue(media["url"].startswith("mock-media://"))
        payload = draft()
        payload["content"] += '<img src="' + media["url"] + '" alt="封面">'
        receipt = self.adapter.create_draft(payload, "draft1")
        restarted = MockWechatAdapter(self.path)
        self.assertEqual(restarted.upload_media(self.asset, "media1"), media)
        self.assertEqual(restarted.create_draft(payload, "draft1"), receipt)
        self.assertEqual(restarted.find_operation("draft1"),
                         {"status": "found", "receipt": receipt})
        self.assertEqual(restarted.get_draft(receipt["media_id"])["payload"], payload)
        self.assertEqual(self.count("mock_media"), 1)
        self.assertEqual(self.count("mock_drafts"), 1)
        self.assertNotIn("/private", json.dumps(media))
        self.assertNotIn(b"/private/local", self.path.read_bytes())
        self.assertEqual(receipt["status"], "draft_uploaded")
        self.assertTrue(receipt["simulation"])

    def test_update_preserves_media_id_and_is_payload_bound(self):
        created = self.adapter.create_draft(draft(), "create")
        changed = draft()
        changed["title"] = "更新后标题"
        updated = self.adapter.update_draft(created["media_id"], changed, "update")
        self.assertEqual(updated["media_id"], created["media_id"])
        self.assertEqual(self.adapter.get_draft(created["media_id"])["payload"], changed)
        self.assertEqual(self.adapter.update_draft(created["media_id"], changed, "update"), updated)
        self.assertEqual(self.count("mock_drafts"), 1)
        changed["title"] = "另一个标题"
        with self.assertRaises(IdempotencyConflict):
            self.adapter.update_draft(created["media_id"], changed, "update")
        with self.assertRaises(IdempotencyConflict):
            self.adapter.create_draft(draft(), "update")

    def test_operation_collision_cannot_change_media_or_target(self):
        self.adapter.upload_media(self.asset, "media")
        changed = copy.deepcopy(self.asset)
        changed["sha256"] = "b" * 64
        with self.assertRaises(IdempotencyConflict):
            self.adapter.upload_media(changed, "media")
        one = self.adapter.create_draft(draft(), "one")["media_id"]
        two = self.adapter.create_draft(draft(), "two")["media_id"]
        self.adapter.update_draft(one, draft(), "update")
        with self.assertRaises(IdempotencyConflict):
            self.adapter.update_draft(two, draft(), "update")

    def test_failure_and_expired_token_have_no_remote_side_effect(self):
        for scenario, error in (("failure", UploadFailure), ("token_expired", TokenExpired)):
            with self.subTest(scenario=scenario):
                broken = MockWechatAdapter(self.path, scenario=scenario)
                for call in (lambda: broken.upload_media(self.asset, "media-" + scenario),
                             lambda: broken.create_draft(draft(), "draft-" + scenario)):
                    with self.assertRaises(error):
                        call()
                self.assertEqual(self.adapter.find_operation("draft-" + scenario),
                                 {"status": "absent"})
        self.assertEqual(self.count("mock_operations"), 0)
        self.assertEqual(self.count("mock_media"), 0)
        self.assertEqual(self.count("mock_drafts"), 0)
        with self.assertRaises(TokenExpired):
            MockWechatAdapter(self.path, "token_expired").find_operation("query")

    def test_unknown_after_commit_reconciles_media_create_and_update(self):
        for kind in ("media", "create", "update"):
            with self.subTest(kind=kind):
                operation = "uncertain-" + kind
                target = self.adapter.create_draft(draft(), "setup")["media_id"]
                unknown = MockWechatAdapter(self.path, "unknown_after_commit")
                def call(adapter):
                    if kind == "media":
                        return adapter.upload_media(self.asset, operation)
                    if kind == "create":
                        return adapter.create_draft(draft(), operation)
                    return adapter.update_draft(target, draft(), operation)
                with self.assertRaises(ResultUnknown):
                    call(unknown)
                lookup = MockWechatAdapter(self.path).find_operation(operation)
                self.assertEqual(lookup["status"], "found")
                self.assertEqual(call(unknown), lookup["receipt"])
                self.assertEqual(call(self.adapter), lookup["receipt"])

    def test_unknown_before_commit_blocks_blind_retry_even_after_restart(self):
        unknown = MockWechatAdapter(self.path, "unknown_before_commit")
        for operation, call in (
            ("uncertain-media", lambda adapter: adapter.upload_media(self.asset, "uncertain-media")),
            ("uncertain-draft", lambda adapter: adapter.create_draft(draft(), "uncertain-draft")),
        ):
            with self.assertRaises(ResultUnknown):
                call(unknown)
            self.assertEqual(self.adapter.find_operation(operation), {"status": "unknown"})
            with self.assertRaises(ResultUnknown):
                call(MockWechatAdapter(self.path))
        self.assertEqual(self.count("mock_media"), 0)
        self.assertEqual(self.count("mock_drafts"), 0)

    def test_unknown_update_does_not_modify_draft(self):
        receipt = self.adapter.create_draft(draft(), "create")
        changed = draft()
        changed["title"] = "不能确认的新版本"
        with self.assertRaises(ResultUnknown):
            MockWechatAdapter(self.path, "unknown_before_commit").update_draft(
                receipt["media_id"], changed, "update")
        self.assertEqual(self.adapter.get_draft(receipt["media_id"])["payload"], draft())

    def test_missing_draft_has_no_update_side_effect(self):
        with self.assertRaises(DraftNotFound):
            self.adapter.get_draft("missing")
        with self.assertRaises(DraftNotFound):
            self.adapter.update_draft("missing", draft(), "update")
        self.assertEqual(self.adapter.find_operation("update"), {"status": "absent"})

    def test_receipts_are_detached_copies(self):
        receipt = self.adapter.create_draft(draft(), "create")
        receipt["simulation"] = False
        lookup = self.adapter.find_operation("create")
        lookup["receipt"]["status"] = "published"
        self.assertTrue(self.adapter.find_operation("create")["receipt"]["simulation"])
        self.assertEqual(self.adapter.find_operation("create")["receipt"]["status"], "draft_uploaded")

    def test_dirty_html_credentials_external_images_and_unbounded_input_rejected(self):
        dirty = [
            '<script>alert(1)</script>', '<p onclick="alert(1)">bad</p>',
            '<img src="https://example.com/tracker.png">',
            '<img src="data:image/png;base64,AAAA">',
            '<a href="jav&#x61;script:alert(1)">bad</a>',
            '<p style="background-color:url(https://example.com)">bad</p>',
            '<p style="color:e\\78pression(alert(1))">bad</p>',
            '<iframe src="https://example.com"></iframe>', '<!-- unreviewed -->',
        ]
        for index, html in enumerate(dirty):
            with self.subTest(html=html):
                payload = draft()
                payload["content"] = html
                with self.assertRaises(InvalidPayload):
                    self.adapter.create_draft(payload, "bad-" + str(index))
        for value in ({"access_token": "example-secret"}, {"title": "x" * 500_001},
                      {"source_url": "https://user:password@example.com/"},
                      {"text": "sk-" + "a" * 30}, {"x": float("nan")},
                      {"url": "https://example.com/?access_token=secret"}):
            with self.assertRaises(InvalidPayload):
                self.adapter.upload_media(value, "invalid")
        self.assertEqual(self.count("mock_operations"), 0)

    def test_fixed_errors_no_publication_surface_and_live_fails_closed(self):
        for error in (AdapterError, UploadFailure, ResultUnknown, TokenExpired,
                      CapabilityUnconfirmed, InvalidPayload, IdempotencyConflict):
            self.assertEqual(str(error("secret access_token=do-not-store")), error.code)
        for mode in ("live", "production", "browser", "MOCK", None):
            with self.assertRaises(CapabilityUnconfirmed):
                make_adapter(mode, self.path)
        self.assertIsInstance(make_adapter("mock", self.path), MockWechatAdapter)
        for name in ("publish", "mass_send", "send", "login", "refresh_token"):
            self.assertFalse(hasattr(self.adapter, name))
        self.assertEqual(self.adapter.find_operation("absent"), {"status": "absent"})

    def test_unrelated_database_is_rejected_without_mutation_and_own_file_is_private(self):
        other = Path(self.tmp.name) / "x-state.sqlite3"
        with closing(sqlite3.connect(other)) as db:
            with db:
                db.execute("CREATE TABLE posts (id TEXT)")
                db.execute("INSERT INTO posts VALUES('x-post')")
        before = other.read_bytes()
        with self.assertRaises(InvalidPayload):
            MockWechatAdapter(other)
        self.assertEqual(other.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
