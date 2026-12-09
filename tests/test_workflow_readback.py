"""Workflow readback regressions: local fake services only, never delivery networks."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.adapter import MockWechatAdapter, ResultUnknown, TokenExpired
from wechat_studio.editorial import CHECKLIST
from wechat_studio.safety import canonical, fingerprint, now_iso
from wechat_studio.workflow import Workflow


class WorkflowReadbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workflows = []
        self.addCleanup(self._close_workflows)

    def _close_workflows(self):
        for workflow in self.workflows:
            workflow.close()

    def prepare(self, backend="mock"):
        self.cfg = config(upload_enabled=True, draft_backend=backend)
        self.state = self.root / "state.sqlite3"
        self.w = Workflow(self.state, self.cfg, clock=lambda: NOW)
        self.workflows.append(self.w)
        self.article = fixture(self.root)
        row = self.w.prepare(self.article, self.root, self.root / "preview")
        self.assertEqual(row["state"], "awaiting_approval", row)
        self.w.approve(self.article["id"], "独立审核者", {key: True for key in CHECKLIST})
        return self.w

    def upload(self):
        return self.w.upload(self.article["id"], confirmed=True)

    def draft_operation(self):
        row = self.w.store.db.execute(
            "SELECT * FROM wc_operations WHERE kind='create_draft' ORDER BY updated_at,id LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row)
        return dict(row)

    def mutate_mock_draft(self, media_id, mutate):
        with self.w.adapter._connect() as db:
            raw = db.execute("SELECT payload FROM mock_drafts WHERE media_id=?", (media_id,)).fetchone()[0]
            payload = json.loads(raw)
            mutate(payload)
            db.execute("UPDATE mock_drafts SET payload=? WHERE media_id=?", (canonical(payload), media_id))

    def mock_count(self):
        with self.w.adapter._connect() as db:
            return db.execute("SELECT count(*) FROM mock_drafts").fetchone()[0]

    def test_cached_uploaded_draft_is_rechecked_and_tampering_becomes_unknown(self):
        self.prepare()
        uploaded = self.upload()
        original_receipt = uploaded["receipt"]
        self.mutate_mock_draft(original_receipt["media_id"],
                               lambda value: value.update(digest="读回摘要已被修改"))
        with patch.object(self.w.adapter, "create_draft", side_effect=AssertionError("no repeat write")):
            cached = self.upload()
        self.assertEqual(cached["state"], "upload_unknown")
        self.assertEqual(cached["receipt"], original_receipt)
        self.assertEqual(self.draft_operation()["state"], "unknown")
        self.assertEqual(self.mock_count(), 1)

    def test_media_callback_cannot_replace_reviewed_body_snapshot(self):
        self.prepare()
        preview = Path(self.w.store.get(self.article["id"])["preview"]["body_html"])
        approved_body = preview.read_text()
        adapter = self.w._adapter()
        original = adapter.upload_media
        def change_body_during_media(asset, operation_id):
            receipt = original(asset, operation_id)
            preview.write_text(approved_body.replace("结构化输出能帮助", "未经审核的新增主张能帮助"))
            return receipt
        with patch.object(adapter, "upload_media", side_effect=change_body_during_media):
            row = self.upload()
        self.assertEqual(row["state"], "draft_uploaded", row)
        payload = adapter.get_draft(row["receipt"]["media_id"])["payload"]
        self.assertNotIn("未经审核的新增主张", payload["content"])
        self.assertIn("结构化输出能帮助", payload["content"])
        self.assertTrue(row["receipt"]["readback"]["matched"])
        self.assertEqual(self.mock_count(), 1)

    def test_full_markdown_sample_uses_the_same_mock_api_and_verified_image_order(self):
        base = Path(__file__).resolve().parents[1] / "examples" / "wechat"
        article = json.loads((base / "workbuddy.article.json").read_text())
        from datetime import datetime
        checked_at = max(datetime.fromisoformat(s["retrieved_at"]) for s in article["sources"])
        self.w = Workflow(self.root / "markdown.sqlite3", config(upload_enabled=True, draft_backend="wechat_api_mock"),
                          clock=lambda: checked_at)
        self.workflows.append(self.w)
        row = self.w.prepare(article, base, self.root / "preview")
        self.assertEqual(row["state"], "awaiting_approval")
        self.w.approve(article["id"], "模拟测试审核员", {k: True for k in CHECKLIST})
        result = self.w.upload(article["id"], confirmed=True)
        self.assertEqual(result["state"], "draft_uploaded", result)
        self.assertEqual(result["receipt"]["readback"]["statistics"]["expected"]["images"], 2)
        self.assertEqual(result["receipt"]["readback"]["statistics"]["expected"]["links"], 3)
        self.assertTrue(result["receipt"]["readback"]["matched"])
        self.assertTrue(self.w.reconcile(article["id"])["confirmed"])

    def test_failed_explicit_reconciliation_downgrades_previous_success(self):
        self.prepare()
        uploaded = self.upload()
        self.mutate_mock_draft(uploaded["receipt"]["media_id"],
                               lambda value: value.update(title="另一个标题"))
        report = self.w.reconcile(self.article["id"])
        self.assertFalse(report["confirmed"])
        self.assertEqual(report["state"], "upload_unknown")
        self.assertEqual(report["delivery_writes"], 0)
        self.assertEqual(report["receipt"], uploaded["receipt"])
        self.assertEqual(self.mock_count(), 1)

    def test_one_found_create_and_one_unknown_create_cannot_confirm(self):
        self.prepare()
        uploaded = self.upload()
        operation = self.draft_operation()
        payload = json.loads(operation["expected_payload"])
        payload["title"] = "另一项结果不明的草稿请求"
        digest = fingerprint(payload)
        op = fingerprint({"article_id": self.article["id"], "kind": "create_draft", "payload": digest})
        uncertain = MockWechatAdapter(self.w.adapter.path, scenario="unknown_before_commit")
        with self.assertRaises(ResultUnknown):
            uncertain.create_draft(payload, op)
        self.w.store.db.execute(
            "INSERT INTO wc_operations(id,article_id,kind,payload_hash,state,updated_at,expected_payload) "
            "VALUES(?,?,?,?,'unknown',?,?)",
            (op, self.article["id"], "create_draft", digest, now_iso(), canonical(payload)))
        report = self.w.reconcile(self.article["id"])
        self.assertFalse(report["confirmed"])
        self.assertEqual(report["state"], "upload_unknown")
        self.assertEqual(report["delivery_writes"], 0)
        self.assertEqual(report["receipt"], uploaded["receipt"])
        self.assertEqual({item["status"] for item in report["operations"]
                          if item["kind"] == "create_draft"}, {"found", "unknown"})
        self.assertEqual(self.mock_count(), 1)

    def test_unknown_write_then_expired_read_stays_unknown_and_keeps_receipt(self):
        self.prepare()
        adapter = self.w._adapter()
        original_create, original_find = adapter.create_draft, adapter.find_operation
        attempted = {}

        def committed_but_unknown(payload, operation_id):
            receipt = original_create(payload, operation_id)
            attempted.update(id=operation_id, receipt=receipt)
            # Simulate a saved provisional receipt before an uncertain verification.
            self.w.store.db.execute("UPDATE wc_operations SET receipt=? WHERE id=?",
                                    (canonical(receipt), operation_id))
            raise ResultUnknown()

        def expired_verification(operation_id):
            if operation_id == attempted.get("id"):
                raise TokenExpired()
            return original_find(operation_id)

        with patch.object(adapter, "create_draft", side_effect=committed_but_unknown), \
             patch.object(adapter, "find_operation", side_effect=expired_verification):
            uploaded = self.upload()
            # An unresolved write remains unresolved on later calls while the
            # read token is unavailable; expired reads cannot grant a retry.
            repeated = self.upload()
            self.assertEqual(repeated["state"], "upload_unknown")
        self.assertEqual(uploaded["state"], "upload_unknown")
        operation = self.draft_operation()
        self.assertEqual(operation["state"], "unknown")
        self.assertEqual(json.loads(operation["receipt"]), attempted["receipt"])
        self.assertEqual(self.mock_count(), 1)
        recovered = self.w.reconcile(self.article["id"])
        self.assertTrue(recovered["confirmed"])
        self.assertEqual(recovered["state"], "draft_uploaded")
        self.assertEqual(recovered["delivery_writes"], 0)
        self.assertEqual(self.mock_count(), 1)

    def test_api_harmless_normalization_passes_workflow_and_restart_reconciliation(self):
        self.prepare("wechat_api_mock")
        adapter = self.w._adapter()
        server = adapter.transport
        original_request = server.request

        def normalize_after_create(method, path, **kwargs):
            result = original_request(method, path, **kwargs)
            if path == "/cgi-bin/draft/add" and "media_id" in result:
                with server.state.connect() as db:
                    row = db.execute("SELECT article FROM mock_api_drafts WHERE media_id=?",
                                     (result["media_id"],)).fetchone()
                    payload = json.loads(row["article"])
                    payload["content"] = payload["content"].replace("font-size:16px", "font-size:17px")
                    db.execute("UPDATE mock_api_drafts SET article=? WHERE media_id=?",
                               (canonical(payload), result["media_id"]))
            return result

        with patch.object(server, "request", side_effect=normalize_after_create):
            uploaded = self.upload()
        self.assertEqual(uploaded["state"], "draft_uploaded", uploaded)
        operation = self.draft_operation()
        expected = json.loads(operation["expected_payload"])
        observed = adapter.get_draft(uploaded["receipt"]["media_id"])["payload"]
        self.assertNotEqual(fingerprint(expected), fingerprint(observed))
        self.assertEqual(fingerprint(expected), operation["payload_hash"])
        self.assertTrue(uploaded["receipt"]["readback"]["matched"])
        self.assertEqual(uploaded["receipt"]["readback"]["hashes"]["expected_raw"], operation["payload_hash"])
        # Reconciliation must use durable operation evidence, not preview/source files.
        (self.root / "cover.png").unlink()
        self.w.close()
        self.workflows.remove(self.w)
        self.w = Workflow(self.state, self.cfg, clock=lambda: NOW)
        self.workflows.append(self.w)
        report = self.w.reconcile(self.article["id"])
        self.assertTrue(report["confirmed"], report)
        self.assertEqual(report["state"], "draft_uploaded")
        self.assertEqual(report["delivery_writes"], 0)
        self.assertEqual(self.w.adapter.list_drafts()["total_count"], 1)
        self.assertFalse(any(call["path"] in ("/cgi-bin/draft/add", "/cgi-bin/draft/update",
                                              "/cgi-bin/material/add_material", "/cgi-bin/media/uploadimg")
                             for call in self.w.adapter.transport.calls))

    def test_payload_snapshot_is_draft_only_and_bound_to_original_raw_hash(self):
        self.prepare()
        uploaded = self.upload()
        operation = self.draft_operation()
        expected = json.loads(operation["expected_payload"])
        self.assertEqual(fingerprint(expected), operation["payload_hash"])
        self.assertNotIn(str(self.root), operation["expected_payload"])
        self.assertTrue(all(row[0] is None for row in self.w.store.db.execute(
            "SELECT expected_payload FROM wc_operations WHERE kind!='create_draft'")))
        expected["digest"] = "快照更改不能改变已绑定操作"
        self.w.store.db.execute("UPDATE wc_operations SET expected_payload=? WHERE id=?",
                                (canonical(expected), operation["id"]))
        report = self.w.reconcile(self.article["id"])
        self.assertFalse(report["confirmed"])
        self.assertEqual(report["state"], "upload_unknown")
        self.assertEqual(report["receipt"], uploaded["receipt"])
        self.assertEqual(self.mock_count(), 1)

    def test_legacy_without_snapshot_accepts_raw_exact_but_rejects_normalization(self):
        self.prepare()
        uploaded = self.upload()
        operation = self.draft_operation()
        self.w.store.db.execute("UPDATE wc_operations SET expected_payload=NULL WHERE id=?", (operation["id"],))
        self.assertTrue(self.w.reconcile(self.article["id"])["confirmed"])
        self.mutate_mock_draft(uploaded["receipt"]["media_id"], lambda value: value.update(
            content=value["content"].replace("font-size:16px", "font-size:17px")))
        report = self.w.reconcile(self.article["id"])
        self.assertFalse(report["confirmed"])
        self.assertEqual(report["state"], "upload_unknown")
        self.assertEqual(self.mock_count(), 1)

    def test_legacy_api_cannot_use_adapter_normalization_report_as_missing_snapshot(self):
        self.prepare("wechat_api_mock")
        uploaded = self.upload()
        operation = self.draft_operation()
        self.w.store.db.execute("UPDATE wc_operations SET expected_payload=NULL WHERE id=?", (operation["id"],))
        self.assertTrue(self.w.reconcile(self.article["id"])["confirmed"])
        server = self.w.adapter.transport
        with server.state.connect() as db:
            row = db.execute("SELECT article FROM mock_api_drafts WHERE media_id=?",
                             (uploaded["receipt"]["media_id"],)).fetchone()
            observed = json.loads(row["article"])
            observed["content"] = observed["content"].replace("font-size:16px", "font-size:17px")
            db.execute("UPDATE mock_api_drafts SET article=? WHERE media_id=?",
                       (canonical(observed), uploaded["receipt"]["media_id"]))
        # The API has its own trustworthy snapshot and legitimately normalizes it,
        # but the workflow's old raw-only operation cannot inherit a new proof.
        found = self.w.adapter.find_operation(operation["id"])
        self.assertEqual(found["status"], "found")
        self.assertTrue(found["receipt"]["readback"]["matched"])
        report = self.w.reconcile(self.article["id"])
        self.assertFalse(report["confirmed"])
        self.assertEqual(report["state"], "upload_unknown")
        self.assertEqual(self.w.adapter.list_drafts()["total_count"], 1)

    def test_legacy_eight_column_operations_get_nullable_snapshot_without_rebinding(self):
        state = self.root / "legacy.sqlite3"
        receipt = {"media_id": "mock-draft-" + "a" * 32,
                   "status": "draft_uploaded", "simulation": True}
        values = ("historical-operation", "historical-article", "create_draft",
                  "b" * 64, "complete", 2, canonical(receipt), now_iso())
        with closing(sqlite3.connect(state)) as db:
            with db:
                db.execute("CREATE TABLE wc_operations(id TEXT PRIMARY KEY,article_id TEXT NOT NULL,"
                           "kind TEXT NOT NULL,payload_hash TEXT NOT NULL,state TEXT NOT NULL,"
                           "attempts INTEGER NOT NULL DEFAULT 0,receipt TEXT,updated_at TEXT NOT NULL)")
                db.execute("INSERT INTO wc_operations VALUES(?,?,?,?,?,?,?,?)", values)
        for _ in range(2):
            workflow = Workflow(state, config(), clock=lambda: NOW)
            try:
                columns = list(workflow.store.db.execute("PRAGMA table_info(wc_operations)"))
                added = [column for column in columns if column[1] == "expected_payload"]
                self.assertEqual(len(added), 1)
                self.assertEqual(added[0][3], 0)  # Nullable; no invented historical payload.
                operation = dict(workflow.store.db.execute("SELECT * FROM wc_operations").fetchone())
                self.assertIsNone(operation.pop("expected_payload"))
                self.assertEqual(tuple(operation.values()), values)
            finally:
                workflow.close()


if __name__ == "__main__":
    unittest.main()
