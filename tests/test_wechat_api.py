"""HTTP-shaped contract simulation only: no token, account, network or live upload."""

import copy
import hashlib
import json
import random
import socket
import sqlite3
import struct
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tests.helpers import fixture
from wechat_studio.adapter import (CapabilityUnconfirmed, IdempotencyConflict, InvalidPayload,
                                   ResultUnknown, TokenExpired, UploadFailure)
from wechat_studio.safety import fingerprint
from wechat_studio.wechat_api import (MockWechatHTTP, SIMULATED_TOKEN, WechatAPIAdapter,
                                     WechatAPIRejected)


def big_png_bytes(*, width=700, height=500):
    """A valid baseline PNG above 1 MB, built from incompressible RGB rows."""

    def chunk(kind, value):
        return (struct.pack("!I", len(value)) + kind + value
                + struct.pack("!I", zlib.crc32(kind + value)))

    rng = random.Random(20261025)
    raw = b"".join(b"\x00" + rng.randbytes(width * 3) for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


class WechatAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        article = fixture(self.root)
        self.asset = {**article["assets"][0], "path": str(self.root / "cover.png")}
        self.journal, self.server_path = self.root / "journal.sqlite3", self.root / "server.sqlite3"
        self.server = MockWechatHTTP(self.server_path)
        self.adapter = WechatAPIAdapter(self.journal, transport=self.server)
        self.cover = self.adapter.upload_cover(self.asset, "cover")
        self.payload = {"title": "核对结构化输出的文档", "digest": "先定义字段，再核对事实。",
                        "content": '<section><p>公开文档说明</p><img src="' + self.cover["url"]
                                   + '" alt="自制封面"><a href="https://www.python.org/">来源</a></section>',
                        "author": "内容作者", "thumb_media_id": self.cover["media_id"],
                        "show_cover_pic": 1, "need_open_comment": 0, "only_fans_can_comment": 0,
                        "content_source_url": "https://www.python.org/"}

    def restart(self, scenario="success", **kwargs):
        self.server = MockWechatHTTP(self.server_path, scenario, **kwargs)
        self.adapter = WechatAPIAdapter(self.journal, transport=self.server)
        return self.adapter

    def drafts(self):
        return self.adapter.list_drafts()["total_count"]

    def test_multipart_cover_inline_routes_and_path_token_redaction(self):
        inline_asset = {**self.asset, "id": "inline", "role": "inline"}
        inline = self.adapter.upload_inline_image(inline_asset, "inline")
        self.assertEqual(self.cover["media_id_kind"], "wechat_permanent")
        self.assertEqual(inline["media_id_kind"], "local_inline_reference")
        self.assertTrue(inline["url"].startswith("https://mmbiz.qpic.cn/mock/"))
        self.assertEqual(inline["payload_hash"], fingerprint(inline_asset))
        self.assertEqual(self.cover["payload_hash"], fingerprint(self.asset))
        self.assertEqual([r["path"] for r in self.server.calls],
                         ["/cgi-bin/material/add_material", "/cgi-bin/media/uploadimg"])
        self.assertTrue(all(r["body_bytes"] > 0 for r in self.server.calls))
        logs = json.dumps(self.server.calls)
        for hidden in (str(self.root), SIMULATED_TOKEN, "SIMULATION_SECRET", "access_token"):
            self.assertNotIn(hidden, logs)
            self.assertNotIn(hidden.encode(), self.journal.read_bytes())
            self.assertNotIn(hidden.encode(), self.server_path.read_bytes())
        self.assertEqual(self.adapter.upload_cover(self.asset, "cover"), self.cover)
        self.assertEqual(len(self.server.calls), 2)

    def test_create_get_update_and_journal_idempotency_after_restart(self):
        receipt = self.adapter.create_draft(self.payload, "create")
        self.assertTrue(receipt["simulation"])
        self.assertEqual(receipt["status"], "draft_uploaded")
        self.assertEqual(receipt["receipt_protocol"], "wechat_api_mock_v1")
        self.assertEqual(self.adapter.get_draft(receipt["media_id"])["payload"], self.payload)
        self.restart()
        self.assertEqual(self.adapter.create_draft(self.payload, "create"), receipt)
        self.assertEqual(self.drafts(), 1)
        changed = {**self.payload, "title": "修订后的具体标题"}
        updated = self.adapter.update_draft(receipt["media_id"], changed, "update")
        self.assertEqual(updated["media_id"], receipt["media_id"])
        self.assertEqual(self.adapter.get_draft(receipt["media_id"])["payload"], changed)
        self.assertEqual(self.adapter.find_operation("update")["status"], "found")
        with self.assertRaises(IdempotencyConflict):
            self.adapter.update_draft(receipt["media_id"], self.payload, "update")

    def test_complete_pagination_list_and_get_scan(self):
        # Seed an existing simulated account using wire-shaped calls, not a fake
        # operation-id endpoint. The client must walk both pages to take a snapshot.
        for index in range(23):
            response = self.server.request("POST", "/cgi-bin/draft/add",
                query={"access_token": SIMULATED_TOKEN},
                json={"articles": [{**self.payload, "title": "历史草稿 " + str(index)}]})
            self.assertIn("media_id", response)
        first, last = self.adapter.list_drafts(0, 20), self.adapter.list_drafts(20, 20)
        self.assertEqual((first["item_count"], last["item_count"]), (20, 3))
        self.assertEqual(first["total_count"], 23)
        self.assertEqual(len(self.adapter._snapshot()), 23)
        self.adapter.create_draft(self.payload, "new")
        self.assertEqual(self.drafts(), 24)

    def test_article_field_limits_match_official_contract(self):
        # Official article limits: title <= 32 chars, author <= 16 chars,
        # digest <= 120 chars, content < 20000 chars, source URL <= 1 KB.
        cases = [
            {**self.payload, "title": "题" * 33},
            {**self.payload, "author": "作" * 17},
            {**self.payload, "digest": "摘" * 121},
            {**self.payload, "content": "<section><p>" + "正" * 20_000 + "</p></section>"},
            {**self.payload, "content_source_url": "https://example.com/" + "a" * 1024},
        ]
        for index, payload in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(InvalidPayload):
                self.adapter.create_draft(payload, "over-limit-" + str(index))
        self.assertEqual(self.drafts(), 0)
        boundary = {**self.payload, "title": "题" * 32, "author": "作" * 16}
        receipt = self.adapter.create_draft(boundary, "at-limit")
        self.assertEqual(receipt["status"], "draft_uploaded")
        self.assertEqual(self.adapter.get_draft(receipt["media_id"])["payload"], boundary)

    def test_inline_upload_rejects_one_megabyte_but_cover_may_be_larger(self):
        # Official uploadimg limit: image below 1 MB. Permanent material
        # accepts larger images, so the same file remains a valid cover.
        data = big_png_bytes()
        self.assertGreaterEqual(len(data), 1_000_000)
        path = self.root / "big.png"
        path.write_bytes(data)
        asset = {**self.asset, "id": "big", "path": str(path),
                 "sha256": hashlib.sha256(data).hexdigest()}
        with self.assertRaises(InvalidPayload):
            self.adapter.upload_inline_image({**asset, "role": "inline"}, "big-inline")
        cover = self.adapter.upload_cover(asset, "big-cover")
        self.assertEqual(cover["media_id_kind"], "wechat_permanent")
        self.assertEqual([r["path"] for r in self.server.calls],
                         ["/cgi-bin/material/add_material"] * 2)

    def test_media_url_wire_accepts_wechat_http_and_https_hosts(self):
        # Regression (live, 2026-10-26): material/add_material answers
        # with an "http://mmbiz.qpic.cn/..." url. The wire-mode media-URL
        # check required https, so every real cover upload was rejected
        # as ResultUnknown after WeChat had already accepted the file.
        from wechat_studio.wechat_api import _media_url

        self.assertTrue(_media_url("http://mmbiz.qpic.cn/mmbiz_png/x/0?wx_fmt=png",
                                    wire_mode=True))
        self.assertTrue(_media_url("https://mmbiz.qpic.cn/mmbiz_png/x/0", wire_mode=True))
        self.assertTrue(_media_url("http://mmbiz.qlogo.cn/x", wire_mode=True))
        self.assertFalse(_media_url("http://mmbiz.qpic.cn.evil.example/x", wire_mode=True))
        self.assertFalse(_media_url("https://example.com/x", wire_mode=True))
        self.assertFalse(_media_url("ftp://mmbiz.qpic.cn/x", wire_mode=True))
        self.assertFalse(_media_url("http://user@mmbiz.qpic.cn/x", wire_mode=True))
        self.assertFalse(_media_url("http://mmbiz.qpic.cn/x#frag", wire_mode=True))
        self.assertFalse(_media_url(None, wire_mode=True))

    def test_unknown_after_commit_found_by_list_get_not_operation_lookup(self):
        self.restart("unknown_after_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "uncertain")
        self.restart()
        result = self.adapter.find_operation("uncertain")
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["receipt"]["payload_hash"], fingerprint(self.payload))
        self.assertEqual(self.drafts(), 1)
        self.assertEqual(self.adapter.create_draft(self.payload, "uncertain"), result["receipt"])
        paths = {r["path"] for r in self.server.calls}
        self.assertIn("/cgi-bin/draft/batchget", paths)
        self.assertIn("/cgi-bin/draft/get", paths)
        self.assertFalse(any("operation" in path for path in paths))
        self.assertNotIn("uncertain", self.adapter.get_draft(result["receipt"]["media_id"])["payload"]["content"])

    def test_zero_matches_stays_unknown_and_never_blindly_retries(self):
        self.restart("unknown_before_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "zero")
        self.restart()
        self.assertEqual(self.adapter.find_operation("zero"), {"status": "unknown"})
        before = len(self.server.calls)
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "zero")
        self.assertEqual(len(self.server.calls), before)
        self.assertEqual(self.drafts(), 0)
        self.assertEqual(self.adapter.find_operation("missing-journal"), {"status": "unknown"})

    def test_multiple_matches_and_preexisting_match_are_ambiguous(self):
        self.restart("unknown_after_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "duplicate")
        self.restart()
        self.server.request("POST", "/cgi-bin/draft/add", query={"access_token": SIMULATED_TOKEN},
                            json={"articles": [self.payload]})
        self.assertEqual(self.adapter.find_operation("duplicate"), {"status": "unknown"})
        # An old equal draft in the pre-write snapshot is never attributed to an
        # unknown-before-commit attempt, even though it is an exact content match.
        old_payload = {**self.payload, "title": "已经存在的唯一标题"}
        self.adapter.create_draft(old_payload, "existing")
        self.restart("unknown_before_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(old_payload, "old-match")
        self.restart()
        self.assertEqual(self.adapter.find_operation("old-match"), {"status": "unknown"})

    def test_unknown_update_verifies_identity_and_changed_payload(self):
        receipt = self.adapter.create_draft(self.payload, "original")
        changed = {**self.payload, "title": "确实修改的新标题"}
        self.restart("unknown_after_commit", fault_path="/cgi-bin/draft/update")
        with self.assertRaises(ResultUnknown):
            self.adapter.update_draft(receipt["media_id"], changed, "update")
        self.restart()
        self.assertEqual(self.adapter.find_operation("update")["status"], "found")
        self.assertEqual(self.adapter.get_draft(receipt["media_id"])["payload"], changed)

    def test_unchanged_unknown_update_cannot_prove_it_ran(self):
        receipt = self.adapter.create_draft(self.payload, "original")
        self.restart("unknown_after_commit", fault_path="/cgi-bin/draft/update")
        with self.assertRaises(ResultUnknown):
            self.adapter.update_draft(receipt["media_id"], self.payload, "unchanged")
        self.restart()
        self.assertEqual(self.adapter.find_operation("unchanged"), {"status": "unknown"})

    def test_unknown_media_does_not_use_draft_lookup_or_retry(self):
        inline = {**self.asset, "id": "inline", "role": "inline"}
        self.restart("unknown_after_commit", fault_path="/cgi-bin/media/uploadimg")
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_media(inline, "unknown-media")
        self.restart()
        self.assertEqual(self.adapter.find_operation("unknown-media"), {"status": "unknown"})
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_media(inline, "unknown-media")
        self.assertEqual(self.server.calls, [])

    def test_token_expiry_stops_and_explicit_refresh_uses_only_simulation_sentinels(self):
        self.restart("token_expired")
        with self.assertRaises(TokenExpired):
            self.adapter.create_draft(self.payload, "token")
        self.assertFalse(any(r["path"] == "/cgi-bin/draft/add" for r in self.server.calls))
        refresh = self.adapter.refresh_simulated_token()
        self.assertEqual(refresh["status"], "simulated_token_refreshed")
        self.assertNotIn("access_token", refresh)
        self.adapter.create_draft(self.payload, "token")
        self.assertEqual(self.drafts(), 1)

    def test_official_shaped_errors_are_fixed_and_known_failure_can_retry(self):
        self.restart("failure")
        with self.assertRaises(UploadFailure):
            self.adapter.create_draft(self.payload, "failure")
        self.assertEqual(self.adapter.find_operation("failure"), {"status": "absent"})
        self.restart()
        self.adapter.create_draft(self.payload, "failure")
        self.assertEqual(self.drafts(), 1)
        self.restart("failure", error_code=48001)
        with self.assertRaisesRegex(WechatAPIRejected, "^wechat_api_rejected$"):
            self.adapter.create_draft({**self.payload, "title": "权限未确认"}, "permission")

    def test_malformed_success_after_commit_requires_reconciliation(self):
        self.restart("invalid_response")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "malformed")
        self.restart()
        self.assertEqual(self.adapter.find_operation("malformed")["status"], "found")

    def test_transport_server_binding_and_simulation_marker_cannot_be_bypassed(self):
        class PretendTransport:
            simulation, server_identity = True, "pretend"

            def request(self, *args, **kwargs):
                raise AssertionError("untrusted request must never execute")

        class SubclassTransport(MockWechatHTTP):
            def request(self, *args, **kwargs):
                raise AssertionError("overridden request must never execute")

        for transport in (PretendTransport(), SubclassTransport(self.root / "subclass.sqlite3")):
            with self.assertRaises(CapabilityUnconfirmed):
                WechatAPIAdapter(self.root / "pretend.sqlite3", transport=transport)
        for marker in (False, 1, "true", None):
            server = MockWechatHTTP(self.root / (str(marker) + ".sqlite3"))
            server.simulation = marker
            with self.assertRaises(CapabilityUnconfirmed):
                WechatAPIAdapter(self.root / "unsafe.sqlite3", transport=server)
        other = MockWechatHTTP(self.root / "other-server.sqlite3")
        with self.assertRaises(CapabilityUnconfirmed):
            WechatAPIAdapter(self.journal, transport=other)
        self.server.simulation = False
        with self.assertRaises(CapabilityUnconfirmed):
            self.adapter.list_drafts()

    def test_verification_errors_after_committed_create_are_unknown_then_reconciled(self):
        for index, error_code in enumerate((42001, 45009, 40007, 48001)):
            with self.subTest(error_code=error_code):
                real_request = self.server.request

                def unavailable_get(method, path, **kwargs):
                    if path == "/cgi-bin/draft/get":
                        if error_code == 42001:
                            self.server.expired = True
                        return {"errcode": error_code, "errmsg": "untrusted external text"}
                    return real_request(method, path, **kwargs)

                operation = "verification-error-" + str(index)
                payload = {**self.payload, "title": "后续核对错误 " + str(index)}
                # No existing draft is scanned: use separate journals/servers per case.
                if index:
                    self.server = MockWechatHTTP(self.root / ("verification-server-" + str(index)))
                    self.adapter = WechatAPIAdapter(self.root / ("verification-journal-" + str(index)),
                                                    transport=self.server)
                    cover = self.adapter.upload_cover(self.asset, "cover")
                    payload["thumb_media_id"] = cover["media_id"]
                    payload["content"] = '<p>核对失败不会证明创建失败。</p><img src="' + cover["url"] + '">'
                    real_request = self.server.request
                with patch.object(self.server, "request", side_effect=unavailable_get):
                    with self.assertRaises(ResultUnknown):
                        self.adapter.create_draft(payload, operation)
                self.assertEqual(self.adapter._row(operation)["state"], "unknown")
                with self.server.state.connect() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM mock_api_drafts").fetchone()[0], 1)
                if error_code == 42001:
                    with self.assertRaises(TokenExpired):
                        self.adapter.find_operation(operation)
                self.adapter.refresh_simulated_token()
                self.assertEqual(self.drafts(), 1)
                self.assertEqual(self.adapter.find_operation(operation)["status"], "found")

    def test_unsafe_content_unowned_images_and_credentials_never_reach_service(self):
        original_count = len(self.server.calls)
        for html in ('<script>alert(1)</script>', '<p onclick="alert(1)">x</p>',
                     '<img src="https://example.com/stolen.png">',
                     '<img src="https://mmbiz.qpic.cn/mock/' + "a" * 32 + '/0">',
                     '<p>appsecret=should-not-persist</p>'):
            with self.assertRaises(InvalidPayload):
                self.adapter.create_draft({**self.payload, "content": html}, "unsafe")
        altered = copy.deepcopy(self.asset)
        altered["scope"] = "x_attachment"
        with self.assertRaises(InvalidPayload):
            self.adapter.upload_media(altered, "x-only")
        self.assertEqual(len(self.server.calls), original_count)

    def test_incomplete_pagination_cannot_establish_reconciliation(self):
        self.restart("unknown_after_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "partial")
        self.restart()
        real_request = self.server.request

        def incomplete(method, path, **kwargs):
            if path == "/cgi-bin/draft/batchget":
                return {"total_count": 2, "item_count": 0, "item": []}
            return real_request(method, path, **kwargs)

        with patch.object(self.server, "request", side_effect=incomplete):
            self.assertEqual(self.adapter.find_operation("partial"), {"status": "unknown"})

    def test_no_network_and_no_publication_or_credential_surface(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network forbidden")), \
             patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            receipt = self.adapter.create_draft(self.payload, "offline")
            self.assertTrue(self.adapter.get_draft(receipt["media_id"])["simulation"])
        for name in ("publish", "mass_send", "send", "login", "load_credentials"):
            self.assertFalse(hasattr(self.adapter, name))
        with self.assertRaises(CapabilityUnconfirmed):
            self.server.request("POST", "/cgi-bin/freepublish/submit")

    def test_foreign_database_and_parent_links_are_refused_before_writes(self):
        foreign = self.root / "foreign.sqlite3"
        with closing(sqlite3.connect(foreign)) as db:
            with db:
                db.execute("CREATE TABLE posts(id TEXT)")
        before = foreign.read_bytes()
        with self.assertRaises(InvalidPayload):
            MockWechatHTTP(foreign)
        self.assertEqual(foreign.read_bytes(), before)
        with self.assertRaises(InvalidPayload):
            WechatAPIAdapter(foreign, transport=self.server)
        self.assertEqual(foreign.read_bytes(), before)
        destination = self.root / "untouched"
        destination.mkdir()
        link = self.root / "alias"
        link.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(InvalidPayload):
            MockWechatHTTP(link / "server.sqlite3")
        with self.assertRaises(InvalidPayload):
            WechatAPIAdapter(link / "journal.sqlite3", transport=self.server)
        self.assertEqual(list(destination.iterdir()), [])

    def test_write_readback_accepts_only_harmless_normalization_and_keeps_raw_binding(self):
        payload = {**self.payload, "content": self.payload["content"].replace(
            "公开文档说明", "A &amp; B 公开文档说明")}
        real_request = self.server.request

        def normalize_get(method, path, **kwargs):
            result = real_request(method, path, **kwargs)
            if path == "/cgi-bin/draft/get" and "news_item" in result:
                result["news_item"][0]["content"] = result["news_item"][0]["content"].replace(
                    "<p>", '<p style="font-size:17px; color:#333">  ').replace("&amp;", "&#38;")
            return result

        with patch.object(self.server, "request", side_effect=normalize_get):
            receipt = self.adapter.create_draft(payload, "normalized")
            self.assertTrue(receipt["readback"]["matched"])
            self.assertEqual(receipt["payload_hash"], fingerprint(payload))
            self.assertNotEqual(receipt["readback"]["hashes"]["expected_raw"],
                                receipt["readback"]["hashes"]["observed_raw"])
            self.assertEqual(self.adapter.find_operation("normalized")["status"], "found")
        self.assertEqual(self.drafts(), 1)

    def test_unknown_result_recovers_with_normalized_list_and_details(self):
        self.restart("unknown_after_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "normalized-unknown")
        self.restart()
        with self.server.state.connect() as db:
            row = db.execute("SELECT media_id,article FROM mock_api_drafts").fetchone()
            changed = json.loads(row["article"])
            changed["content"] = changed["content"].replace("<p>", '<p style="font-size:17px"> ')
            db.execute("UPDATE mock_api_drafts SET article=? WHERE media_id=?",
                       (json.dumps(changed), row["media_id"]))
        result = self.adapter.find_operation("normalized-unknown")
        self.assertEqual(result["status"], "found")
        self.assertTrue(result["receipt"]["readback"]["matched"])
        self.assertEqual(result["receipt"]["payload_hash"], fingerprint(self.payload))
        self.assertEqual(self.drafts(), 1)

    def test_wrong_readback_link_or_image_is_unknown_and_never_rewritten(self):
        real_request = self.server.request

        def wrong_get(method, path, **kwargs):
            result = real_request(method, path, **kwargs)
            if path == "/cgi-bin/draft/get" and "news_item" in result:
                result["news_item"][0]["content"] = result["news_item"][0]["content"].replace(
                    'alt="自制封面"', 'alt="错误图片说明"')
            return result

        with patch.object(self.server, "request", side_effect=wrong_get):
            with self.assertRaises(ResultUnknown):
                self.adapter.create_draft(self.payload, "wrong-readback")
            self.assertEqual(self.adapter._row("wrong-readback")["state"], "unknown")
            self.assertEqual(self.adapter.find_operation("wrong-readback"), {"status": "unknown"})
            writes = sum(r["path"] == "/cgi-bin/draft/add" for r in self.server.calls)
            with self.assertRaises(ResultUnknown):
                self.adapter.create_draft(self.payload, "wrong-readback")
            self.assertEqual(sum(r["path"] == "/cgi-bin/draft/add" for r in self.server.calls), writes)
        self.assertEqual(self.drafts(), 1)

    def test_timeout_after_create_stays_unknown_and_later_readback_recovers(self):
        real_request = self.server.request

        def timeout_get(method, path, **kwargs):
            if path == "/cgi-bin/draft/get":
                raise TimeoutError("external credentials must not escape")
            return real_request(method, path, **kwargs)

        with patch.object(self.server, "request", side_effect=timeout_get):
            with self.assertRaisesRegex(ResultUnknown, "^result_unknown$"):
                self.adapter.create_draft(self.payload, "timeout-readback")
        self.assertEqual(self.adapter._row("timeout-readback")["state"], "unknown")
        result = self.adapter.find_operation("timeout-readback")
        self.assertEqual(result["status"], "found")
        self.assertTrue(result["receipt"]["readback"]["matched"])
        self.assertEqual(self.drafts(), 1)

    def test_committed_find_rechecks_body_instead_of_trusting_old_receipt(self):
        receipt = self.adapter.create_draft(self.payload, "committed")
        with self.server.state.connect() as db:
            altered = {**self.payload, "content": self.payload["content"].replace("公开文档", "未经核实")}
            db.execute("UPDATE mock_api_drafts SET article=? WHERE media_id=?",
                       (json.dumps(altered), receipt["media_id"]))
        self.assertEqual(self.adapter.find_operation("committed"), {"status": "unknown"})
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "committed")
        self.assertEqual(self.drafts(), 1)

    def test_legacy_nonempty_raw_snapshot_is_not_reinterpreted_as_normalized_proof(self):
        self.adapter.create_draft({**self.payload, "title": "既有草稿"}, "existing")
        self.restart("unknown_after_commit")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "legacy")
        with self.adapter.state.connect() as db:
            db.execute("UPDATE wc_api_operations SET before_snapshot=? WHERE operation_id='legacy'",
                       (json.dumps({"old-id": "a" * 64}),))
        self.restart()
        self.assertEqual(self.adapter.find_operation("legacy"), {"status": "unknown"})
        self.assertEqual(self.drafts(), 2)


if __name__ == "__main__":
    unittest.main()
