"""High-level delivery gates cover fresh, cached and reconciled adapter receipts."""

import copy
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.adapter import MockWechatAdapter, ResultUnknown, UploadFailure
from wechat_studio.editorial import CHECKLIST
from wechat_studio.safety import canonical
from wechat_studio.wechat_api import MockWechatHTTP, WechatAPIAdapter
from wechat_studio.workflow import Workflow


def fake_media(**changes):
    return {"media_id": "mock-media-" + "a" * 32,
            "url": "mock-media://" + "a" * 32,
            "status": "media_uploaded", "simulation": True, **changes}


class ReceiptGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.remote = self.root / "remote.sqlite3"
        self.adapter = MockWechatAdapter(self.remote)
        self.work = Workflow(self.root / "state.sqlite3", config(upload_enabled=True),
                             clock=lambda: NOW, adapter=self.adapter)
        self.article = fixture(self.root)
        self.work.prepare(self.article, self.root, self.root / "preview")
        self.work.approve(self.article["id"], "独立审核者", {k: True for k in CHECKLIST})

    def tearDown(self):
        self.work.close()
        self.temp.cleanup()

    def upload(self):
        return self.work.upload(self.article["id"], confirmed=True)

    def operations(self):
        return [dict(r) for r in self.work.store.db.execute(
            "SELECT * FROM wc_operations ORDER BY kind")]

    def remote_drafts(self):
        with closing(sqlite3.connect(self.remote)) as db:
            return db.execute("SELECT count(*) FROM mock_drafts").fetchone()[0]

    def assert_unknown_media(self, result):
        self.assertEqual(result["state"], "upload_unknown", result)
        operations = self.operations()
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["kind"], "media_cover")
        self.assertEqual(operations[0]["state"], "unknown")
        self.assertIsNone(operations[0]["receipt"])
        self.assertEqual(self.remote_drafts(), 0)

    def test_arbitrary_adapter_with_simulation_marker_is_never_invoked(self):
        class Untrusted:
            simulation = True

            def __init__(self):
                self.calls = []

            def upload_media(self, *args):
                self.calls.append("upload_media")
                return fake_media()

            def create_draft(self, *args):
                self.calls.append("create_draft")
                return {"status": "draft_uploaded", "simulation": True}

        injected = Untrusted()
        self.work.adapter = injected
        result = self.upload()
        self.assertEqual(result["state"], "upload_failed")
        self.assertEqual(result["reason"], "non_simulated_adapter_forbidden")
        self.assertEqual(injected.calls, [])
        self.assertEqual(self.operations(), [])

    def test_subclass_cannot_override_an_allowed_adapter_to_run_external_code(self):
        class OverriddenMock(MockWechatAdapter):
            def upload_media(self, *args):
                raise AssertionError("Subclass method must never execute")

        self.work.adapter = OverriddenMock(self.root / "subclass.sqlite3")
        result = self.upload()
        self.assertEqual(result["reason"], "non_simulated_adapter_forbidden")
        self.assertEqual(self.operations(), [])

    def test_fresh_non_simulated_media_success_is_unknown_without_draft_creation(self):
        with patch.object(self.adapter, "upload_media", return_value=fake_media(simulation=False)), \
             patch.object(self.adapter, "create_draft") as create:
            result = self.upload()
        create.assert_not_called()
        self.assert_unknown_media(result)

    def test_shaped_but_nonexistent_media_is_not_upload_proof(self):
        with patch.object(self.adapter, "upload_media", return_value=fake_media()), \
             patch.object(self.adapter, "create_draft") as create:
            result = self.upload()
        create.assert_not_called()
        self.assert_unknown_media(result)

    def test_fresh_malformed_media_success_is_unknown_without_draft_creation(self):
        for receipt in (None, {}, fake_media(url="https://example.net/unlicensed.png"),
                        fake_media(media_id="not-a-mock-media-id")):
            with self.subTest(receipt=receipt):
                # Each malformed response needs a fresh operation, not a retry of
                # the previous unknown. Reset only this test's local fixture journal.
                self.work.store.db.execute("DELETE FROM wc_operations")
                self.work.store.change(self.article["id"], "approved")
                with patch.object(self.adapter, "upload_media", return_value=receipt), \
                     patch.object(self.adapter, "create_draft") as create:
                    result = self.upload()
                create.assert_not_called()
                self.assert_unknown_media(result)

    def test_fake_draft_success_requires_a_real_matching_mock_draft(self):
        receipts = [
            {"media_id": "not-a-mock-draft", "status": "draft_uploaded", "simulation": True},
            {"media_id": "mock-draft-" + "b" * 32, "status": "draft_uploaded", "simulation": True},
        ]
        for receipt in receipts:
            with self.subTest(receipt=receipt):
                self.work.store.db.execute("DELETE FROM wc_operations")
                self.work.store.change(self.article["id"], "approved")
                with patch.object(self.adapter, "create_draft", return_value=receipt):
                    result = self.upload()
                self.assertEqual(result["state"], "upload_unknown", result)
                operations = {r["kind"]: r for r in self.operations()}
                self.assertEqual(operations["media_cover"]["state"], "complete")
                self.assertEqual(operations["create_draft"]["state"], "unknown")
                self.assertIsNone(operations["create_draft"]["receipt"])
                self.assertEqual(self.remote_drafts(), 0)

    def test_tampered_cached_complete_media_never_causes_a_new_write(self):
        with patch.object(self.adapter, "create_draft", side_effect=UploadFailure()):
            self.assertEqual(self.upload()["state"], "upload_failed")
        media = next(r for r in self.operations() if r["kind"] == "media_cover")
        tampered = {**json.loads(media["receipt"]), "url": "https://example.net/unlicensed.png"}
        self.work.store.db.execute("UPDATE wc_operations SET receipt=? WHERE id=?",
                                   (canonical(tampered), media["id"]))
        with patch.object(self.adapter, "upload_media") as upload, \
             patch.object(self.adapter, "create_draft") as create:
            result = self.upload()
        self.assertEqual(result["state"], "upload_unknown")
        upload.assert_not_called()
        create.assert_not_called()
        self.assertEqual(self.remote_drafts(), 0)
        changed = next(r for r in self.operations() if r["id"] == media["id"])
        self.assertEqual(changed["state"], "unknown")
        self.assertEqual(changed["attempts"], media["attempts"])

    def test_found_receipt_on_retry_is_validated_before_any_new_write(self):
        with patch.object(self.adapter, "upload_media", side_effect=UploadFailure()):
            self.assertEqual(self.upload()["state"], "upload_failed")
        attempts = self.operations()[0]["attempts"]
        with patch.object(self.adapter, "find_operation", return_value={
                "status": "found", "receipt": fake_media(simulation=False)}), \
             patch.object(self.adapter, "upload_media") as upload, \
             patch.object(self.adapter, "create_draft") as create:
            result = self.upload()
        upload.assert_not_called()
        create.assert_not_called()
        self.assert_unknown_media(result)
        self.assertEqual(self.operations()[0]["attempts"], attempts)

    def test_found_receipt_after_unknown_or_failure_is_also_validated(self):
        for failure in (ResultUnknown(), UploadFailure()):
            with self.subTest(failure=type(failure).__name__):
                self.work.store.db.execute("DELETE FROM wc_operations")
                self.work.store.change(self.article["id"], "approved")
                with patch.object(self.adapter, "upload_media", side_effect=failure), \
                     patch.object(self.adapter, "find_operation", return_value={
                         "status": "found", "receipt": fake_media(simulation=False)}), \
                     patch.object(self.adapter, "create_draft") as create:
                    result = self.upload()
                create.assert_not_called()
                self.assert_unknown_media(result)

    def test_api_media_receipt_payload_hash_is_bound_to_the_approved_asset(self):
        server = MockWechatHTTP(self.root / "api-server.sqlite3")
        api = WechatAPIAdapter(self.root / "api-journal.sqlite3", transport=server)
        self.work.adapter = api
        self.work.cfg["draft_backend"] = "wechat_api_mock"
        original = api.upload_media

        def mismatched(asset, operation_id):
            receipt = copy.deepcopy(original(asset, operation_id))
            receipt["payload_hash"] = "0" * 64
            return receipt

        with patch.object(api, "upload_media", side_effect=mismatched), \
             patch.object(api, "create_draft") as create:
            result = self.upload()
        create.assert_not_called()
        self.assertEqual(result["state"], "upload_unknown")
        self.assertEqual(self.operations()[0]["state"], "unknown")
        self.assertFalse(any(call["path"] == "/cgi-bin/draft/add" for call in server.calls))
        self.assertEqual(api.list_drafts()["total_count"], 0)


if __name__ == "__main__":
    unittest.main()
