"""Unified HTTPS adapter tested with memory DNS/TLS/sockets, never real WeChat.

The intentionally live-shaped class exercises only local test fixtures. All account
confirmations below are fake declarations for tests, not a production authorization.
"""

from contextlib import redirect_stderr, redirect_stdout
import http.client
import io
import json
from functools import partial
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.helpers import fixture
from tests.wechat_wire_fixture import (ADD, COVER, GET, INLINE, LIST, TOKEN, UPDATE,
                                       MemoryWechat, memory_wechat)
from wechat_studio.adapter import (CapabilityUnconfirmed, IPNotWhitelisted, IdempotencyConflict,
                                   InvalidPayload, ResultUnknown, TokenExpired, UploadFailure)
from wechat_studio.safety import WorkflowError, fingerprint
from wechat_studio.wechat_api import (MEDIA_BINDING_VERSION, MockWechatHTTP, WechatAPIAdapter, WechatNotDispatched,
                                     WechatQueryLimit, WechatRetryLimit, WechatTargetBusy,
                                     WechatUpdateConflict, validate_wire_media_receipt)
from wechat_studio.wechat_connection import connection_profile
from wechat_studio.wechat_http import WechatHTTPS, _Connection
from wechat_studio.wechat_tokens import TokenManager, WechatCredentials, account_fingerprint
from wechat_studio.workflow import Workflow


APP_ID = "MEMORY_ONLY_APP_ID"
APP_SECRET = "MEMORY_ONLY_PRIVATE_SECRET"
ACCOUNT = account_fingerprint(APP_ID)


def profile(**changes):
    value = connection_profile()
    value["account_fingerprint"] = ACCOUNT
    for key in ("account_permissions_confirmed", "api_contract_confirmed",
                "network_access_confirmed", "credential_access_confirmed"):
        value[key] = True
    value["capabilities"] = {key: True for key in value["capabilities"]}
    value.update(changes)
    return value


class UnifiedWechatHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        article = fixture(self.root)
        self.asset = {**article["assets"][0], "path": str(self.root / "cover.png")}
        self.journal = self.root / "https-journal.sqlite3"
        self.server = MemoryWechat()
        context = memory_wechat(self.server)
        self.wire = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.adapter = self.client()

    def client(self, *, journal=None, config=None, network=True, credentials=True,
               provider=None, fingerprint=ACCOUNT):
        transport = WechatHTTPS(fingerprint, allow_network=network)
        provider = provider or (lambda: WechatCredentials(APP_ID, APP_SECRET))
        manager = TokenManager(transport, provider, allow_credentials=credentials)
        return WechatAPIAdapter(journal or self.journal, transport=transport,
                                token_manager=manager, access_profile=config or profile())

    def media(self, adapter=None):
        adapter = adapter or self.adapter
        cover = adapter.upload_cover(self.asset, "cover")
        inline = adapter.upload_inline_image({**self.asset, "id": "inline", "role": "inline"}, "inline")
        self.payload = {"title": "核对结构化输出的文档", "digest": "先定义字段，再核对事实。",
                        "content": '<section><p>第一段保留事实与来源。</p><p>第二段说明适用范围。</p>'
                                   '<img src="' + inline["url"] + '" alt="自制流程图">'
                                   '<a href="https://www.python.org/">来源</a></section>',
                        "author": "内容作者", "thumb_media_id": cover["media_id"],
                        "show_cover_pic": 1, "need_open_comment": 0,
                        "only_fans_can_comment": 0, "content_source_url": "https://www.python.org/"}
        return cover, inline

    def confirmation(self, operation_id="create", **changes):
        value = {"reviewer": "离线测试审核人", "confirmed": True,
                 "account_fingerprint": ACCOUNT,
                 "expected_payload_hash": self.adapter._row(operation_id)["payload_hash"]}
        value.update(changes)
        return value

    def test_create_update_get_list_use_real_shaped_ids_and_read_extensions(self):
        cover, inline = self.media()
        self.assertEqual(cover["media_id"], "Opaque/Cover-1+==")
        self.assertIsNone(inline["media_id"])
        self.assertTrue(inline["reference_id"].startswith("local-inline-"))
        self.assertEqual(inline["media_id_kind"], "local_inline_reference")
        self.assertFalse(cover["simulation"])
        self.assertEqual(cover["account_fingerprint"], ACCOUNT)
        created = self.adapter.create_draft(self.payload, "create")
        self.assertEqual(created["media_id"], "Opaque/News-1+==")
        self.assertFalse(created["simulation"])
        self.assertEqual(created["receipt_protocol"], "wechat_draft_https_v1")
        self.assertTrue(created["readback"]["matched"])
        read = self.adapter.get_draft(created["media_id"])
        self.assertEqual(read["payload"], self.payload)
        self.assertNotIn("thumb_url", read["payload"])
        self.assertEqual(self.adapter.list_drafts()["total_count"], 1)
        changed = {**self.payload, "title": "修订后的文档核对方法"}
        updated = self.adapter.update_draft(created["media_id"], changed, "update")
        self.assertTrue(updated["readback"]["matched"])
        self.assertEqual(self.adapter.get_draft(created["media_id"])["payload"], changed)
        self.assertEqual(self.server.count(TOKEN), 1)
        self.assertEqual(self.server.count(ADD), 1)
        self.assertEqual(self.server.count(UPDATE), 1)
        calls = [call for call in self.server.calls if call["path"] in {COVER, INLINE}]
        self.assertTrue(all(call["multipart"] and call["request_bytes"] > 0 for call in calls))
        sent = b"".join(b"".join(sock.sent) for sock in self.wire["sockets"])
        self.assertTrue(b'"media_id":"Opaque/News-1+=="' in sent)
        self.assertTrue(all(sock.closed for sock in self.wire["sockets"]))

    def test_create_accepts_empty_content_source_url(self):
        # Regression (live, 2026-10-26): the official draft contract makes
        # content_source_url optional, but the generic payload validator
        # rejected "" as a non-URL, so every source-less draft (and every
        # source-less readback) failed with InvalidPayload.
        self.media()
        created = self.adapter.create_draft(
            {**self.payload, "content_source_url": ""}, "create")
        self.assertEqual(created["media_id"], "Opaque/News-1+==")
        read = self.adapter.get_draft(created["media_id"])
        self.assertEqual(read["payload"]["content_source_url"], "")

    def test_create_rejects_non_https_content_source_url(self):
        self.media()
        with self.assertRaises(InvalidPayload):
            self.adapter.create_draft(
                {**self.payload, "content_source_url": "http://example.com/x"}, "create")

    def test_ip_not_whitelisted_from_token_endpoint_is_distinct(self):
        # Official errcode 40164: the remedy is an operator whitelist change,
        # so it must surface as its own fixed code, not a dispatch failure.
        self.server.fault(TOKEN, {"errcode": 40164, "errmsg": "ip not in whitelist"})
        with self.assertRaises(IPNotWhitelisted) as caught:
            self.adapter.list_drafts()
        self.assertEqual(caught.exception.code, "wechat_ip_not_whitelisted")

    def test_ip_not_whitelisted_from_write_is_distinct_and_retryable(self):
        self.media()
        self.server.fault(ADD, {"errcode": 40164, "errmsg": "ip not in whitelist"})
        with self.assertRaises(IPNotWhitelisted):
            self.adapter.create_draft(self.payload, "create")
        # A whitelist rejection committed nothing remotely; the operation is
        # marked failed (retryable after the fix), never unknown.
        self.assertEqual(self.adapter._row("create")["state"], "failed")

    def test_list_drafts_accepts_reported_total_above_legacy_bound(self):
        # The contract caps each call at 20 items; total_count is a reported
        # total with no documented ceiling.
        self.server.fault(LIST, {"total_count": 5000, "item_count": 0, "item": []})
        page = self.adapter.list_drafts()
        self.assertEqual(page["total_count"], 5000)
        self.assertEqual(page["item"], [])

    def test_global_and_explicit_http_debug_cannot_print_wire_credentials_or_content(self):
        output, errors, connections, responses = io.StringIO(), io.StringIO(), [], []
        original_init, original_getresponse = _Connection.__init__, _Connection.getresponse

        def noisy_init(connection, *args, **kwargs):
            original_init(connection, *args, **kwargs)
            # Exercise both the inherited stdlib setter and the adapter's setter.
            http.client.HTTPConnection.set_debuglevel(connection, 1)
            connection.set_debuglevel(99)
            connection.debuglevel = 99
            self.assertEqual(connection.debuglevel, 0)
            connections.append(connection)

        def checked_getresponse(connection):
            response = original_getresponse(connection)
            self.assertEqual(response.debuglevel, 0)
            response.debuglevel = 99
            self.assertEqual(response.debuglevel, 0)
            responses.append(response)
            return response

        with patch.object(http.client.HTTPConnection, "debuglevel", 1), \
             patch.object(http.client.HTTPResponse, "debuglevel", 1, create=True), \
             patch.object(_Connection, "__init__", noisy_init), \
             patch.object(_Connection, "getresponse", checked_getresponse), \
             redirect_stdout(output), redirect_stderr(errors):
            self.media()
            created = self.adapter.create_draft(self.payload, "create")
            read = self.adapter.get_draft(created["media_id"])
        self.assertEqual(read["payload"], self.payload)
        self.assertTrue(created["readback"]["matched"])
        self.assertGreaterEqual(len(connections), 7)
        self.assertEqual(len(responses), len(connections))
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "")
        for secret in (APP_ID, APP_SECRET, "MEMORY_ONLY_ACCESS_1", self.payload["content"]):
            self.assertNotIn(secret, output.getvalue() + errors.getvalue())
        self.assertEqual(self.server.count(TOKEN), 1)
        self.assertEqual(self.server.count(ADD), 1)

    def test_unknown_before_commit_survives_restart_without_rewrite(self):
        self.media()
        self.server.fault(ADD, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.adapter._row("create")["attempts"], 1)
        self.adapter = self.client()
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        found = self.adapter.find_operation("create")
        self.assertEqual(found["status"], "unknown")
        self.assertEqual(found["candidate_count"], 0)
        self.assertEqual(self.server.count(ADD), 1)
        self.assertEqual(self.adapter._row("create")["attempts"], 1)

    def test_create_acknowledging_preexisting_id_stays_unknown_after_restart(self):
        self.media()
        old_id = self.server.seed(self.payload)
        self.server.fault(ADD, {"media_id": old_id})
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        row = self.adapter._row("create")
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(json.loads(row["receipt"])["media_id"], old_id)
        self.adapter = self.client()
        gets, adds = self.server.count(GET), self.server.count(ADD)
        self.assertEqual(self.adapter.find_operation("create")["status"], "unknown")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        with self.assertRaises(ResultUnknown):
            self.adapter.confirm_unknown_draft("create", old_id, self.confirmation())
        self.assertEqual(self.server.count(GET), gets)
        self.assertEqual(self.server.count(ADD), adds)
        self.assertEqual(len(self.server.drafts), 1)

    def test_mutated_journal_binding_is_refused_before_credentials_or_network(self):
        for key, value in (("server", "wechat-account-" + "b" * 64),
                           ("mode", "mock"), ("contract", "different-contract")):
            provider = Mock(return_value=WechatCredentials(APP_ID, APP_SECRET))
            adapter = self.client(journal=self.root / (key + "-journal.sqlite3"), provider=provider)
            with adapter.state.connect() as db:
                db.execute("UPDATE wc_api_meta SET value=? WHERE key=?", (value, key))
            with self.subTest(key=key), self.assertRaises(CapabilityUnconfirmed):
                adapter.upload_cover(self.asset, "cover")
            provider.assert_not_called()
        self.assertEqual(self.server.calls, [])
        self.wire["dns"].assert_not_called()

    def test_missing_journal_is_not_recreated_before_network(self):
        provider = Mock(return_value=WechatCredentials(APP_ID, APP_SECRET))
        adapter = self.client(provider=provider)
        self.journal.unlink()
        with self.assertRaises(CapabilityUnconfirmed):
            adapter.upload_cover(self.asset, "cover")
        self.assertFalse(self.journal.exists())
        provider.assert_not_called()
        self.assertEqual(self.server.calls, [])
        self.wire["dns"].assert_not_called()

    def test_unknown_after_commit_requires_human_confirmation_even_one_candidate(self):
        self.media()
        self.server.fault(ADD, "unknown_after")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.adapter = self.client()
        result = self.adapter.find_operation("create")
        self.assertEqual((result["status"], result["candidate_count"]), ("unknown", 1))
        mid = result["candidates"][0]["media_id"]
        writes = self.server.count(ADD) + self.server.count(UPDATE)
        receipt = self.adapter.confirm_unknown_draft("create", mid, self.confirmation())
        self.assertEqual(receipt["reconciled_by"], "human_verified_existing_draft")
        self.assertTrue(receipt["readback"]["matched"])
        self.assertEqual(writes, self.server.count(ADD) + self.server.count(UPDATE))
        self.assertEqual(self.adapter.find_operation("create")["status"], "found")
        self.assertEqual(self.adapter.create_draft(self.payload, "create")["media_id"], mid)
        self.assertEqual(self.server.count(ADD), 1)

    def test_multiple_matching_candidates_never_auto_claim_one(self):
        self.media()
        self.server.fault(ADD, "unknown_after")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.server.seed(self.payload)
        result = self.adapter.find_operation("create")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["candidate_count"], 2)
        self.assertIsNone(self.adapter._row("create")["receipt"])
        self.assertEqual(self.server.count(ADD), 1)

    def test_preexisting_identical_article_is_not_a_new_candidate(self):
        self.media()
        self.server.seed(self.payload)
        self.server.fault(ADD, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        result = self.adapter.find_operation("create")
        self.assertEqual((result["status"], result["candidate_count"]), ("unknown", 0))
        self.assertEqual(self.server.count(ADD), 1)

    def test_unknown_update_never_auto_claims_known_target_without_ack(self):
        self.media()
        original = self.adapter.create_draft(self.payload, "create")
        changed = {**self.payload, "title": "新的具体标题"}
        self.server.fault(UPDATE, "unknown_after")
        with self.assertRaises(ResultUnknown):
            self.adapter.update_draft(original["media_id"], changed, "update")
        result = self.adapter.find_operation("update")
        self.assertEqual((result["status"], result["candidate_count"]), ("unknown", 1))
        receipt = self.adapter.confirm_unknown_draft("update", original["media_id"],
                                                    self.confirmation("update"))
        self.assertEqual(receipt["media_id"], original["media_id"])
        self.assertEqual(self.server.count(UPDATE), 1)

    def test_failed_update_retry_preserves_first_base_and_detects_concurrent_edit(self):
        self.media()
        for fault, error, state in (("quota", UploadFailure, "failed"),
                                    ("auth", TokenExpired, "token_expired")):
            mid = self.server.seed(self.payload)
            desired = {**self.payload, "title": "已审核的修订稿"}
            operation_id = "retry-" + fault
            self.server.fault(UPDATE, fault)
            with self.subTest(fault=fault), self.assertRaises(error):
                self.adapter.update_draft(mid, desired, operation_id)
            before = self.adapter._row(operation_id)
            self.assertEqual((before["state"], before["attempts"]), (state, 1))
            external = {**self.payload, "title": "另一位编辑的新修订"}
            self.server.drafts[mid] = external.copy()
            self.adapter = self.client()
            writes = self.server.count(UPDATE)
            with self.assertRaises(WechatUpdateConflict):
                self.adapter.update_draft(mid, desired, operation_id)
            self.assertEqual(self.adapter._row(operation_id), before)
            self.assertEqual(self.server.count(UPDATE), writes)
            self.assertEqual(self.server.drafts[mid], external)

    def test_update_retry_accepts_same_semantics_without_replacing_original_base(self):
        self.media()
        mid = self.server.seed(self.payload)
        desired = {**self.payload, "title": "已审核的修订稿"}
        self.server.fault(UPDATE, "quota")
        with self.assertRaises(UploadFailure):
            self.adapter.update_draft(mid, desired, "update")
        snapshot = self.adapter._row("update")["before_snapshot"]
        self.server.drafts[mid]["content"] = self.payload["content"].replace(
            "<p>", '<p style="font-size:17px">')
        self.adapter = self.client()
        receipt = self.adapter.update_draft(mid, desired, "update")
        self.assertTrue(receipt["readback"]["matched"])
        self.assertEqual(self.adapter._row("update")["before_snapshot"], snapshot)
        self.assertEqual(self.adapter._row("update")["attempts"], 2)
        self.assertEqual(self.server.count(UPDATE), 2)
        self.assertEqual(self.server.drafts[mid], desired)

    def test_update_can_establish_first_base_after_undispatched_read_failure(self):
        self.media()
        mid = self.server.seed(self.payload)
        desired = {**self.payload, "title": "已审核的修订稿"}
        self.server.fault(GET, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.update_draft(mid, desired, "update")
        first = self.adapter._row("update")
        self.assertEqual((first["state"], first["attempts"], first["before_snapshot"]),
                         ("not_dispatched", 0, None))
        self.assertEqual(self.server.count(UPDATE), 0)
        self.adapter = self.client()
        self.adapter.update_draft(mid, desired, "update")
        row = self.adapter._row("update")
        self.assertEqual((row["state"], row["attempts"]), ("committed", 1))
        self.assertIsNotNone(json.loads(row["before_snapshot"])["before_normalized_hash"])
        self.assertEqual(self.server.count(UPDATE), 1)

    def test_update_retry_read_failure_or_invalid_body_never_alters_history(self):
        self.media()
        mid = self.server.seed(self.payload)
        desired = {**self.payload, "title": "已审核的修订稿"}
        self.server.fault(UPDATE, "quota")
        with self.assertRaises(UploadFailure):
            self.adapter.update_draft(mid, desired, "update")
        before = self.adapter._row("update")
        for fault in ("unknown_before", {"news_item": []}):
            self.server.fault(GET, fault)
            with self.subTest(fault=fault), self.assertRaises(ResultUnknown):
                self.adapter.update_draft(mid, desired, "update")
            self.assertEqual(self.adapter._row("update"), before)
            self.assertEqual(self.server.count(UPDATE), 1)

    def test_ambiguous_legacy_update_baseline_stops_before_network_or_history_change(self):
        self.media()
        for legacy in (None, json.dumps({"version": "wechat-id-snapshot-v1", "ids": [],
                                        "before_hash": "a" * 64,
                                        "account_fingerprint": ACCOUNT})):
            mid = self.server.seed(self.payload)
            desired = {**self.payload, "title": "已审核的修订稿"}
            operation_id = "legacy-" + str(self.server.draft_count)
            self.server.fault(UPDATE, "quota")
            with self.assertRaises(UploadFailure):
                self.adapter.update_draft(mid, desired, operation_id)
            with self.adapter.state.connect() as db:
                db.execute("UPDATE wc_api_operations SET before_snapshot=? WHERE operation_id=?",
                           (legacy, operation_id))
            before = self.adapter._row(operation_id)
            calls = len(self.server.calls)
            with self.subTest(legacy=legacy), self.assertRaises(ResultUnknown):
                self.adapter.update_draft(mid, desired, operation_id)
            self.assertEqual(self.adapter._row(operation_id), before)
            self.assertEqual(len(self.server.calls), calls)

    def test_pending_update_blocks_new_operation_on_same_target_without_changing_history(self):
        self.media()
        mid = self.server.seed(self.payload)
        desired = {**self.payload, "title": "第一项已审核修订"}
        self.server.fault(UPDATE, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.update_draft(mid, desired, "pending")
        for state in ("executing", "verifying", "unknown"):
            with self.adapter.state.connect() as db:
                db.execute("UPDATE wc_api_operations SET state=? WHERE operation_id='pending'", (state,))
            before = self.adapter._row("pending")
            calls = len(self.server.calls)
            with self.subTest(state=state), self.assertRaises(WechatTargetBusy):
                self.adapter.update_draft(mid, {**desired, "title": "另一项已审核修订"}, "other")
            self.assertEqual(self.adapter._row("pending"), before)
            self.assertIsNone(self.adapter._row("other"))
            self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.server.drafts[mid], self.payload)
        self.assertEqual(self.server.count(UPDATE), 1)

    def test_unknown_create_with_ack_blocks_new_update_of_acknowledged_target(self):
        self.media()
        self.server.fault(GET, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "pending-create")
        before = self.adapter._row("pending-create")
        mid = json.loads(before["receipt"])["media_id"]
        calls = len(self.server.calls)
        with self.assertRaises(WechatTargetBusy):
            self.adapter.update_draft(mid, {**self.payload, "title": "新的修订"}, "update")
        self.assertEqual(self.adapter._row("pending-create"), before)
        self.assertIsNone(self.adapter._row("update"))
        self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.server.count(UPDATE), 0)

    def test_unresolved_other_target_and_explicitly_failed_update_do_not_block_new_target(self):
        self.media()
        pending_mid, free_mid = self.server.seed(self.payload), self.server.seed(self.payload)
        self.server.fault(UPDATE, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.update_draft(pending_mid, {**self.payload, "title": "未决修订"}, "pending")
        pending = self.adapter._row("pending")
        self.adapter.update_draft(free_mid, {**self.payload, "title": "其它目标修订"}, "free")
        self.assertEqual(self.adapter._row("pending"), pending)
        self.server.fault(UPDATE, "quota")
        with self.assertRaises(UploadFailure):
            self.adapter.update_draft(free_mid, {**self.payload, "title": "被明确拒绝的修订"}, "failed")
        failed = self.adapter._row("failed")
        self.adapter.update_draft(free_mid, {**self.payload, "title": "另项已审核修订"}, "new")
        self.assertEqual(self.adapter._row("failed"), failed)
        self.assertEqual(self.server.drafts[free_mid]["title"], "另项已审核修订")

    def test_confirmation_rejects_wrong_account_hash_missing_review_or_non_candidate(self):
        self.media()
        self.server.fault(ADD, "unknown_after")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        mid = next(iter(self.server.drafts))
        for changes, error in (({"account_fingerprint": "wechat-account-" + "b" * 64}, InvalidPayload),
                               ({"confirmed": False}, InvalidPayload),
                               ({"reviewer": " "}, InvalidPayload),
                               ({"expected_payload_hash": "bad"}, ResultUnknown)):
            with self.subTest(changes=changes), self.assertRaises(error):
                self.adapter.confirm_unknown_draft("create", mid, self.confirmation(**changes))
        with self.assertRaises(ResultUnknown):
            self.adapter.confirm_unknown_draft("create", "Other/Opaque+==", self.confirmation())
        self.assertEqual(self.server.count(ADD), 1)
        self.assertEqual(self.adapter._row("create")["state"], "unknown")

    def test_get_failure_after_write_keeps_ack_id_and_recovers_by_get_only(self):
        self.media()
        self.server.fault(GET, "unknown_before")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        row = self.adapter._row("create")
        self.assertEqual(row["state"], "unknown")
        mid = json.loads(row["receipt"])["media_id"]
        self.adapter = self.client()
        counts = {path: self.server.count(path) for path in (ADD, LIST, GET)}
        found = self.adapter.find_operation("create")
        self.assertEqual(found["status"], "found")
        self.assertEqual(found["receipt"]["media_id"], mid)
        self.assertEqual(self.server.count(ADD), counts[ADD])
        self.assertEqual(self.server.count(LIST), counts[LIST])
        self.assertEqual(self.server.count(GET), counts[GET] + 1)

    def test_cached_success_rechecks_current_body_and_blocks_missing_paragraph(self):
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        remote = self.server.drafts[created["media_id"]]
        remote["content"] = remote["content"].replace("<p>第二段说明适用范围。</p>", "")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.adapter._row("create")["state"], "unknown")
        self.assertEqual(self.adapter.find_operation("create")["status"], "unknown")
        self.assertEqual(self.server.count(ADD), 1)

    def test_cached_success_rechecks_same_count_wrong_image_and_key_link(self):
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        remote = self.server.drafts[created["media_id"]]
        remote["content"] = remote["content"].replace("MemoryImage2", "MemoryImage9")
        self.assertEqual(self.adapter.find_operation("create")["status"], "unknown")
        # WeChat strips external anchors at ingestion (live-verified
        # 2026-10-26), so an external destination is not a checkable fact
        # in readback. What stays checked: a WeChat-internal destination,
        # and the citation anchor's visible text as content.
        remote["content"] = self.payload["content"].replace(
            '<a href="https://www.python.org/">来源</a>',
            '<a href="https://mp.weixin.qq.com/s/other">来源</a>')
        self.assertEqual(self.adapter.find_operation("create")["status"], "unknown")
        remote["content"] = self.payload["content"].replace(">来源</a>", ">篡改来源</a>")
        self.assertEqual(self.adapter.find_operation("create")["status"], "unknown")
        self.assertEqual(self.server.count(ADD), 1)

    def test_readback_serialization_forms_still_verify(self):
        # WeChat returns stored content re-serialized (live-verified
        # 2026-10-26): the image address moves to data-src in the https
        # rendition spelling, and external anchors are stripped keeping
        # their text. A committed create must still verify against that
        # form — and the data-src spelling must never be accepted on write.
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        remote = self.server.drafts[created["media_id"]]
        inline_url = self.payload["content"].split('<img src="', 1)[1].split('"', 1)[0]
        readback_url = ("https://" + inline_url.split("://", 1)[1].rsplit("/", 1)[0]
                        + "/640?wx_fmt=png")
        remote["content"] = (self.payload["content"]
                              .replace('<img src="' + inline_url + '"',
                                       '<img data-src="' + readback_url + '"')
                              .replace('<a href="https://www.python.org/">来源</a>', '来源'))
        found = self.adapter.find_operation("create")
        self.assertEqual(found["status"], "found")
        self.assertEqual(found["receipt"]["media_id"], created["media_id"])
        self.assertEqual(self.server.count(ADD), 1)
        with self.assertRaises(InvalidPayload):
            self.adapter.create_draft({**self.payload, "content": remote["content"]}, "create2")

    def test_cached_success_allows_harmless_style_change(self):
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        remote = self.server.drafts[created["media_id"]]
        remote["content"] = remote["content"].replace("<p>", '<p style="color: #333">')
        result = self.adapter.find_operation("create")
        self.assertEqual(result["status"], "found")
        self.assertTrue(result["receipt"]["readback"]["matched"])
        self.assertEqual(self.server.count(ADD), 1)

    def test_unknown_media_is_not_reuploaded_after_restart(self):
        self.server.fault(COVER, "unknown_after")
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_cover(self.asset, "cover")
        self.adapter = self.client()
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_cover(self.asset, "cover")
        result = self.adapter.find_operation("cover")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["reason"], "media_write_cannot_be_inferred_from_drafts")
        self.assertEqual(self.server.count(COVER), 1)
        self.assertEqual(self.adapter._row("cover")["attempts"], 1)

    def test_unknown_media_cannot_be_reuploaded_under_changed_task_or_asset_metadata(self):
        self.server.fault(COVER, "unknown_after")
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_cover(self.asset, "cover")
        self.adapter = self.client()
        changed = {**self.asset, "id": "renamed-cover", "owner": "另一个离线测试标签",
                   "license_basis": "修改说明仍是同一张自制图片"}
        calls = len(self.server.calls)
        for index, asset in enumerate((self.asset, {**self.asset, "id": "renamed-cover"}, changed)):
            with self.subTest(index=index), self.assertRaises(IdempotencyConflict):
                self.adapter.upload_cover(asset, "replacement-" + str(index))
        self.assertEqual(self.server.count(COVER), 1)
        self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.adapter._row("cover")["state"], "unknown")
        for index in range(3):
            self.assertIsNone(self.adapter._row("replacement-" + str(index)))

    def test_committed_media_cannot_be_reuploaded_under_changed_task_or_asset_metadata(self):
        first = self.adapter.upload_cover(self.asset, "cover")
        self.adapter = self.client()
        calls = len(self.server.calls)
        self.assertEqual(self.adapter.upload_cover(self.asset, "cover"), first)
        for index, changes in enumerate(({}, {"id": "new-cover"},
                                          {"id": "new-cover", "owner": "新标签",
                                           "license_basis": "相同图片的新元数据"})):
            with self.subTest(index=index), self.assertRaises(IdempotencyConflict):
                self.adapter.upload_cover({**self.asset, **changes}, "other-" + str(index))
        self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.server.count(COVER), 1)
        self.assertEqual(self.adapter._row("cover")["state"], "committed")

    def test_wire_media_receipt_binds_path_free_durable_metadata_and_survives_local_move(self):
        cover, inline = self.media()
        for operation_id, receipt in (("cover", cover), ("inline", inline)):
            row = self.adapter._row(operation_id)
            metadata = json.loads(row["payload"])
            self.assertNotIn("path", metadata)
            self.assertEqual(receipt["payload_hash"], fingerprint(metadata))
            self.assertEqual(receipt["media_binding_version"], MEDIA_BINDING_VERSION)
            calls = len(self.server.calls)
            self.assertEqual(validate_wire_media_receipt(row, receipt, account_fingerprint=ACCOUNT), receipt)
            self.assertEqual(self.adapter.find_operation(operation_id)["status"], "found")
            self.assertEqual(len(self.server.calls), calls)
        moved = self.root / "moved.png"
        moved.write_bytes((self.root / "cover.png").read_bytes())
        calls = len(self.server.calls)
        self.assertEqual(self.adapter.upload_cover({**self.asset, "path": str(moved)}, "cover"), cover)
        self.assertEqual(len(self.server.calls), calls)

    def test_corrupt_media_receipts_never_allow_cached_success_or_retry(self):
        mutations = ({"payload_hash": "b" * 64}, {"media_binding_version": "legacy"},
                     {"media_id": None}, {"media_id_kind": "local_inline_reference"},
                     {"url": "https://example.com/not-wechat.png"},
                     {"account_fingerprint": "wechat-account-" + "b" * 64},
                     {"status": "draft_uploaded"}, {"simulation": True})
        for index, change in enumerate(mutations):
            adapter = self.client(journal=self.root / ("corrupt-media-" + str(index) + ".sqlite3"))
            receipt = {**adapter.upload_cover(self.asset, "cover"), **change}
            with adapter.state.connect() as db:
                db.execute("UPDATE wc_api_operations SET receipt=? WHERE operation_id='cover'",
                           (json.dumps(receipt),))
                db.execute("UPDATE wc_api_media SET receipt=? WHERE operation_id='cover'",
                           (json.dumps(receipt),))
            calls = len(self.server.calls)
            with self.subTest(change=change), self.assertRaises(ResultUnknown):
                adapter.upload_cover(self.asset, "cover")
            self.assertEqual(adapter._row("cover")["state"], "unknown")
            self.assertEqual(adapter.find_operation("cover")["status"], "unknown")
            self.assertEqual(len(self.server.calls), calls)
            self.assertEqual(adapter._row("cover")["attempts"], 1)

    def test_legacy_path_hashed_wire_media_remains_unknown_without_reupload(self):
        receipt = self.adapter.upload_cover(self.asset, "cover")
        receipt.pop("media_binding_version")
        receipt["payload_hash"] = fingerprint(self.asset)
        with self.adapter.state.connect() as db:
            db.execute("UPDATE wc_api_operations SET receipt=? WHERE operation_id='cover'", (json.dumps(receipt),))
            db.execute("UPDATE wc_api_media SET receipt=? WHERE operation_id='cover'", (json.dumps(receipt),))
        self.adapter = self.client()
        calls = len(self.server.calls)
        self.assertEqual(self.adapter.find_operation("cover")["status"], "unknown")
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_cover(self.asset, "cover")
        self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.adapter._row("cover")["attempts"], 1)
        self.assertNotIn("media_binding_version", json.loads(self.adapter._row("cover")["receipt"]))

    def test_media_table_and_operation_must_agree_before_draft_or_cached_reuse(self):
        self.media()
        with self.adapter.state.connect() as db:
            row = db.execute("SELECT receipt FROM wc_api_media WHERE operation_id='cover'").fetchone()
            changed = {**json.loads(row[0]), "media_id": "Another/Valid-Cover+=="}
            db.execute("UPDATE wc_api_media SET receipt=? WHERE operation_id='cover'", (json.dumps(changed),))
        calls = len(self.server.calls)
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertIsNone(self.adapter._row("create"))
        self.assertEqual(self.adapter._row("cover")["state"], "unknown")
        self.assertEqual(self.adapter.find_operation("cover")["status"], "unknown")
        with self.assertRaises(ResultUnknown):
            self.adapter.upload_cover(self.asset, "cover")
        self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.server.count(ADD), 0)

    def test_deleted_media_copy_or_mutated_operation_metadata_stops_reuse(self):
        for corruption in ("missing_copy", "changed_payload", "orphan_copy"):
            adapter = self.client(journal=self.root / (corruption + ".sqlite3"))
            self.media(adapter)
            with adapter.state.connect() as db:
                if corruption == "missing_copy":
                    db.execute("DELETE FROM wc_api_media WHERE operation_id='cover'")
                elif corruption == "changed_payload":
                    row = adapter._row("cover")
                    metadata = {**json.loads(row["payload"]), "owner": "不匹配的授权标签"}
                    db.execute("UPDATE wc_api_operations SET payload=? WHERE operation_id='cover'",
                               (json.dumps(metadata),))
                else:
                    db.execute("DELETE FROM wc_api_operations WHERE operation_id='cover'")
            calls = len(self.server.calls)
            if corruption == "orphan_copy":
                with self.assertRaises(ResultUnknown):
                    adapter.create_draft(self.payload, "create")
                self.assertIsNone(adapter._row("create"))
            else:
                with self.assertRaises(ResultUnknown):
                    adapter.upload_cover(self.asset, "cover")
                self.assertEqual(adapter.find_operation("cover")["status"], "unknown")
            self.assertEqual(len(self.server.calls), calls)

    def test_inline_receipt_missing_url_or_local_reference_cannot_be_used_in_draft(self):
        self.media()
        receipt = json.loads(self.adapter._row("inline")["receipt"])
        receipt.pop("reference_id")
        with self.adapter.state.connect() as db:
            db.execute("UPDATE wc_api_operations SET receipt=? WHERE operation_id='inline'", (json.dumps(receipt),))
            db.execute("UPDATE wc_api_media SET receipt=? WHERE operation_id='inline'", (json.dumps(receipt),))
        calls = len(self.server.calls)
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.adapter._row("inline")["state"], "unknown")
        self.assertIsNone(self.adapter._row("create"))
        self.assertEqual(len(self.server.calls), calls)

    def test_unreferenced_legacy_corrupt_or_unknown_media_does_not_freeze_new_drafts(self):
        self.media()
        original = self.adapter._row("cover")
        metadata = {**json.loads(original["payload"]), "id": "unrelated-cover"}
        unrelated = {**json.loads(original["receipt"]), "media_id": "Unrelated/Cover+==", "url": None,
                     "payload_hash": fingerprint(metadata)}
        for index, corruption in enumerate(("legacy", "malformed", "unknown", "mismatched_copy")):
            receipt, media_copy, state = dict(unrelated), dict(unrelated), "committed"
            if corruption == "legacy":
                receipt.pop("media_binding_version")
                media_copy = dict(receipt)
            elif corruption == "unknown":
                state = "unknown"
            elif corruption == "mismatched_copy":
                media_copy["payload_hash"] = "b" * 64
            raw = "{" if corruption == "malformed" else json.dumps(receipt)
            media_raw = "{" if corruption == "malformed" else json.dumps(media_copy)
            with self.adapter.state.connect() as db:
                db.execute("INSERT INTO wc_api_operations(operation_id,kind,payload_hash,payload,target,state,"
                           "before_snapshot,receipt,attempts) VALUES('unrelated','cover',?,?,NULL,?,NULL,?,1)",
                           (fingerprint({"payload": metadata, "target": None}), json.dumps(metadata), state, raw))
                db.execute("INSERT INTO wc_api_media VALUES('unrelated','cover',?)", (media_raw,))
            before = self.adapter._row("unrelated")
            creates = self.server.count(ADD)
            with self.subTest(corruption=corruption):
                result = self.adapter.create_draft({**self.payload, "title": "独立草稿" + str(index)},
                                                   "fresh-" + str(index))
                self.assertTrue(result["readback"]["matched"])
                self.assertEqual(self.adapter._row("unrelated"), before)
                self.assertEqual(self.server.count(ADD), creates + 1)
                with self.adapter.state.connect() as db:
                    saved = db.execute("SELECT receipt FROM wc_api_media WHERE operation_id='unrelated'").fetchone()
                    self.assertEqual(saved[0], media_raw)
            with self.adapter.state.connect() as db:
                db.execute("DELETE FROM wc_api_media WHERE operation_id='unrelated'")
                db.execute("DELETE FROM wc_api_operations WHERE operation_id='unrelated'")

    def test_referenced_unknown_media_stops_draft_without_modifying_old_history(self):
        self.media()
        with self.adapter.state.connect() as db:
            db.execute("UPDATE wc_api_operations SET state='unknown' WHERE operation_id='cover'")
        before = self.adapter._row("cover")
        calls = len(self.server.calls)
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.adapter._row("cover"), before)
        self.assertIsNone(self.adapter._row("create"))
        self.assertEqual(len(self.server.calls), calls)

    def test_same_self_created_image_has_separate_cover_and_inline_upload_scope(self):
        cover = self.adapter.upload_cover(self.asset, "cover")
        inline_asset = {**self.asset, "role": "inline", "id": "inline"}
        inline = self.adapter.upload_inline_image(inline_asset, "inline")
        self.assertEqual(self.asset["sha256"], inline_asset["sha256"])
        self.assertIsNotNone(cover["media_id"])
        self.assertIsNone(inline["media_id"])
        self.assertEqual((self.server.count(COVER), self.server.count(INLINE)), (1, 1))
        calls = len(self.server.calls)
        with self.assertRaises(IdempotencyConflict):
            self.adapter.upload_inline_image({**inline_asset, "id": "renamed-inline"}, "another-inline")
        self.assertEqual(len(self.server.calls), calls)

    def test_public_responses_reject_top_level_and_nested_credential_fields_without_leaks(self):
        for path in (GET, LIST, COVER, ADD):
            for nested in (False, True):
                label = path.rsplit("/", 1)[1] + ("-nested" if nested else "-top")
                self.adapter = self.client(journal=self.root / (label + ".sqlite3"))
                if path in {GET, ADD}:
                    self.media()
                if path == GET:
                    created = self.adapter.create_draft(self.payload, "create")
                    response = {"news_item": [self.payload]}
                    action = partial(self.adapter.get_draft, created["media_id"])
                elif path == LIST:
                    response = {"total_count": 0, "item_count": 0, "item": []}
                    action = self.adapter.list_drafts
                elif path == COVER:
                    response = {"media_id": "New/Cover+==",
                                "url": "https://mmbiz.qpic.cn/mmbiz_png/Untrusted/640?wx_fmt=png"}
                    action = partial(self.adapter.upload_cover, self.asset, "cover")
                else:
                    response = {"media_id": "New/Ack+=="}
                    action = partial(self.adapter.create_draft, self.payload, "create")
                sentinel = "MEMORY_RESPONSE_PRIVATE_" + label
                response.update({"debug": [{"credentials": sentinel}]} if nested else {
                    "AccessToken": sentinel})
                self.server.fault(path, response)
                before = self.server.count(path)
                with self.subTest(path=path, nested=nested), \
                     self.assertNoLogs("wechat_studio", level="DEBUG"), \
                     self.assertRaisesRegex(ResultUnknown, "^result_unknown$") as caught:
                    action()
                self.assertEqual(self.server.count(path), before + 1)
                self.assertNotIn(sentinel, repr(caught.exception))
                self.assertNotIn(sentinel, json.dumps(self.adapter.transport.calls))
                self.assertNotIn(sentinel.encode(), self.adapter.state.path.read_bytes())
                self.assertNotIn(sentinel, repr(self.adapter._tokens.status()))
                if path in {COVER, ADD}:
                    self.assertEqual(self.adapter._row("cover" if path == COVER else "create")["state"], "unknown")

    def test_list_response_projects_away_non_sensitive_top_level_extensions(self):
        response = {"total_count": 0, "item_count": 0, "item": [],
                    "request_id": "memory-trace", "diagnostics": {"queue": "memory-only"}}
        self.server.fault(LIST, response)
        result = self.adapter.list_drafts()
        self.assertEqual(result, {"total_count": 0, "item_count": 0, "item": []})
        self.assertNotIn("request_id", result)
        self.assertNotIn("diagnostics", result)

    def test_expired_read_refreshes_once_and_requeries_only_that_read(self):
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        reads, tokens, writes = self.server.count(GET), self.server.count(TOKEN), self.server.count(ADD)
        self.server.fault(GET, "auth")
        self.assertEqual(self.adapter.get_draft(created["media_id"])["payload"], self.payload)
        self.assertEqual(self.server.count(GET), reads + 2)
        self.assertEqual(self.server.count(TOKEN), tokens + 1)
        self.assertEqual(self.server.count(ADD), writes)

    def test_persistent_expired_read_stops_after_one_refresh(self):
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        reads, tokens = self.server.count(GET), self.server.count(TOKEN)
        self.server.fault(GET, "auth", "auth", "auth")
        with self.assertRaises(TokenExpired):
            self.adapter.get_draft(created["media_id"])
        self.assertEqual(self.server.count(GET), reads + 2)
        self.assertEqual(self.server.count(TOKEN), tokens + 1)
        self.assertEqual(len(self.server.faults[GET]), 1)

    def test_expired_write_is_not_automatically_replayed(self):
        self.media()
        tokens = self.server.count(TOKEN)
        self.server.fault(ADD, "auth")
        with self.assertRaises(TokenExpired):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.server.count(ADD), 1)
        self.assertEqual(self.server.count(TOKEN), tokens)
        self.assertEqual(self.adapter._row("create")["state"], "token_expired")
        self.assertEqual(self.adapter.find_operation("create")["status"], "absent")
        # A separate explicit caller action can retry a confirmed rejection.
        self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.server.count(ADD), 2)
        self.assertEqual(self.server.count(TOKEN), tokens + 1)
        self.assertEqual(self.adapter._row("create")["attempts"], 2)

    def test_verification_read_token_failure_still_keeps_write_unknown(self):
        self.media()
        self.server.fault(GET, "auth", "auth")
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.adapter._row("create")["state"], "unknown")
        self.assertIsNotNone(self.adapter._row("create")["receipt"])
        self.assertEqual(self.server.count(ADD), 1)
        self.assertEqual(self.adapter.find_operation("create")["status"], "found")
        self.assertEqual(self.server.count(ADD), 1)

    def test_retry_limit_is_durable_across_restarts(self):
        self.adapter = self.client(config=profile(max_write_attempts=2))
        self.media()
        self.server.fault(ADD, "quota", "quota", "quota")
        for attempt in (1, 2):
            with self.assertRaises(UploadFailure):
                self.adapter.create_draft(self.payload, "create")
            self.assertEqual(self.adapter._row("create")["attempts"], attempt)
            self.adapter = self.client(config=profile(max_write_attempts=2))
        calls = len(self.server.calls)
        with self.assertRaises(WechatRetryLimit):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(len(self.server.calls), calls)
        self.assertEqual(self.server.count(ADD), 2)
        self.assertEqual(self.adapter._row("create")["attempts"], 2)

    def test_query_limit_stops_snapshot_before_write(self):
        self.media()
        self.adapter = self.client(config=profile(max_query_requests=1))
        lists = self.server.count(LIST)
        with self.assertRaises(WechatQueryLimit):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.server.count(LIST), lists + 1)
        self.assertEqual(self.server.count(ADD), 0)
        self.assertEqual(self.adapter._row("create")["attempts"], 0)
        self.assertEqual(self.adapter._row("create")["state"], "not_dispatched")

    def test_query_limit_includes_auth_requery(self):
        self.media()
        created = self.adapter.create_draft(self.payload, "create")
        self.adapter = self.client(config=profile(max_query_requests=1))
        self.server.fault(GET, "auth")
        gets, tokens = self.server.count(GET), self.server.count(TOKEN)
        with self.assertRaises(WechatQueryLimit):
            self.adapter.get_draft(created["media_id"])
        self.assertEqual(self.server.count(GET), gets + 1)
        self.assertEqual(self.server.count(TOKEN), tokens + 1)

    def test_scan_limit_stops_before_write_or_unbounded_listing(self):
        self.media()
        self.server.seed(self.payload)
        self.server.seed({**self.payload, "title": "其它历史草稿"})
        self.adapter = self.client(config=profile(max_scan_items=1))
        lists = self.server.count(LIST)
        with self.assertRaises(ResultUnknown):
            self.adapter.create_draft(self.payload, "create")
        self.assertEqual(self.server.count(LIST), lists + 1)
        self.assertEqual(self.server.count(ADD), 0)
        self.assertEqual(self.adapter._row("create")["attempts"], 0)

    def test_default_network_gate_never_reads_credential_provider(self):
        provider = Mock(return_value=WechatCredentials(APP_ID, APP_SECRET))
        self.adapter = self.client(network=False, provider=provider)
        with self.assertRaises(CapabilityUnconfirmed):
            self.adapter.upload_cover(self.asset, "cover")
        provider.assert_not_called()
        self.assertEqual(self.server.calls, [])
        self.wire["dns"].assert_not_called()

    def test_disabled_credentials_never_reads_provider_or_sends_request(self):
        provider = Mock(return_value=WechatCredentials(APP_ID, APP_SECRET))
        self.adapter = self.client(credentials=False, provider=provider)
        with self.assertRaises(WechatNotDispatched):
            self.adapter.upload_cover(self.asset, "cover")
        provider.assert_not_called()
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.adapter._row("cover")["state"], "not_dispatched")
        self.wire["dns"].assert_not_called()

    def test_unconfirmed_profile_and_missing_permission_never_read_provider(self):
        for missing in ("account_permissions_confirmed", "api_contract_confirmed",
                        "network_access_confirmed", "credential_access_confirmed", "cover_upload"):
            value = profile()
            if missing in value:
                value[missing] = False
            else:
                value["capabilities"][missing] = False
            provider = Mock(return_value=WechatCredentials(APP_ID, APP_SECRET))
            adapter = self.client(config=value, provider=provider)
            with self.subTest(missing=missing), self.assertRaises(CapabilityUnconfirmed):
                adapter.upload_cover(self.asset, "cover")
            provider.assert_not_called()
        self.assertEqual(self.server.calls, [])

    def test_wrong_account_configuration_and_provider_are_rejected(self):
        wrong = "wechat-account-" + "b" * 64
        with self.assertRaises(CapabilityUnconfirmed):
            self.client(fingerprint=wrong)
        provider = Mock(return_value=WechatCredentials("OTHER_MEMORY_ACCOUNT", APP_SECRET))
        self.adapter = self.client(provider=provider)
        with self.assertRaises(WechatNotDispatched):
            self.adapter.upload_cover(self.asset, "cover")
        self.assertEqual(self.server.calls, [])
        self.wire["dns"].assert_not_called()

    def test_journal_cannot_cross_mock_and_https_backends_or_accounts(self):
        mockpath = self.root / "mock-journal.sqlite3"
        MockWechatHTTP(self.root / "mock-server.sqlite3")
        WechatAPIAdapter(mockpath, transport=MockWechatHTTP(self.root / "mock-server.sqlite3"))
        with self.assertRaises(CapabilityUnconfirmed):
            self.client(journal=mockpath)
        with self.assertRaises(CapabilityUnconfirmed):
            WechatAPIAdapter(self.journal, transport=MockWechatHTTP(self.root / "other-server.sqlite3"))
        other_id = "OTHER_MEMORY_ACCOUNT"
        other = account_fingerprint(other_id)
        with self.assertRaises(CapabilityUnconfirmed):
            self.client(fingerprint=other, config=profile(account_fingerprint=other),
                        provider=lambda: WechatCredentials(other_id, APP_SECRET))
        self.assertEqual(self.server.calls, [])

    def test_duplicate_payload_with_new_operation_id_cannot_create_second_draft(self):
        self.media()
        self.adapter.create_draft(self.payload, "create")
        with self.assertRaises(IdempotencyConflict):
            self.adapter.create_draft(self.payload, "different-id")
        self.assertEqual(self.server.count(ADD), 1)

    def test_credentials_tokens_and_external_errors_absent_from_state_and_diagnostics(self):
        self.media()
        self.server.fault(ADD, {"errcode": 48001, "errmsg": APP_SECRET,
                                "echo": "MEMORY_ONLY_ACCESS_1"})
        with self.assertRaisesRegex(Exception, "^wechat_api_rejected$") as caught:
            self.adapter.create_draft(self.payload, "create")
        self.assertNotIn(APP_SECRET, repr(caught.exception))
        diagnostics = json.dumps(self.adapter.transport.calls) + repr(self.adapter._tokens.status())
        diagnostics += repr(self.adapter.transport) + repr(self.adapter._tokens)
        data = self.journal.read_bytes()
        for value in (APP_SECRET, "MEMORY_ONLY_ACCESS_1", APP_ID):
            self.assertNotIn(value, diagnostics)
            self.assertNotIn(value.encode(), data)
        self.assertEqual(self.adapter._row("create")["state"], "rejected")
        self.assertEqual(self.adapter.find_operation("create")["status"], "unknown")
        self.assertEqual(self.server.count(ADD), 1)

    def test_workflow_refuses_https_adapter_even_if_upload_switch_is_true(self):
        workflow = Workflow(self.root / "workflow.sqlite3", {"upload_enabled": True}, adapter=self.adapter)
        self.addCleanup(workflow.close)
        with self.assertRaisesRegex(WorkflowError, "^non_simulated_adapter_forbidden$"):
            workflow._adapter()
        self.assertEqual(self.server.calls, [])

    def test_no_publication_or_mass_send_method_exists(self):
        for name in ("publish", "publish_draft", "mass_send", "sendall", "freepublish"):
            self.assertFalse(hasattr(self.adapter, name))
        for path in ("/cgi-bin/freepublish/submit", "/cgi-bin/message/mass/sendall"):
            with self.assertRaises(CapabilityUnconfirmed):
                self.adapter._call(path, payload={})
        self.assertEqual(self.server.calls, [])


if __name__ == "__main__":
    unittest.main()
