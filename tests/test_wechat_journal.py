"""Synthetic SQLite-only history inspection; no real account, DB or API access."""

from contextlib import closing
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from wechat_studio.readback import VERSION as READBACK_VERSION, compare_draft
from wechat_studio.safety import WorkflowError, canonical, fingerprint
from wechat_studio.wechat_connection import VERSION as CONNECTION_VERSION
from wechat_studio.wechat_journal import inspect_journal


ACCOUNT = "wechat-account-" + "a" * 64
SCHEMA = """
CREATE TABLE wc_api_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE wc_api_operations(operation_id TEXT PRIMARY KEY,kind TEXT NOT NULL,
 payload_hash TEXT NOT NULL,payload TEXT NOT NULL,target TEXT,state TEXT NOT NULL,
 before_snapshot TEXT,receipt TEXT,attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE wc_api_media(operation_id TEXT PRIMARY KEY,kind TEXT NOT NULL,receipt TEXT NOT NULL);
"""


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "journal.sqlite3"
        self.asset = {"id": "cover", "role": "cover", "sha256": "1" * 64,
                      "scope": "wechat", "license": "self_created", "owner": "测试自制",
                      "license_basis": "测试程序绘制几何图", "source_url": None}
        self.url = "https://mmbiz.qpic.cn/mmbiz_png/MemoryImage/640?wx_fmt=png"
        self.payload = {"title": "本地文档核对", "digest": "先保留事实和来源。", "author": "离线作者",
                        "content": '<section><p>真实接口没有在本测试运行。</p><img src="' + self.url
                                   + '" alt="自制图"><a href="https://www.python.org/">来源</a></section>',
                        "thumb_media_id": "OpaqueCover+==", "show_cover_pic": 1,
                        "need_open_comment": 0, "only_fans_can_comment": 0,
                        "content_source_url": "https://www.python.org/"}

    def sql(self, sql, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(sql, args)

    def make(self, *, mode="https", legacy=False, populated=True):
        schema = SCHEMA.replace(",attempts INTEGER NOT NULL DEFAULT 0", "") if legacy else SCHEMA
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(schema)
            db.executemany("INSERT INTO wc_api_meta VALUES(?,?)", [
                ("server", ACCOUNT if mode == "https" else "1" * 32), ("mode", mode)])
            if mode == "https":
                db.execute("INSERT INTO wc_api_meta VALUES('contract',?)", (CONNECTION_VERSION,))
        self.mode = mode
        if not populated:
            return
        if mode == "mock":
            self.payload["thumb_media_id"] = "mock-cover-1"
        base = {"simulation": mode == "mock", "receipt_protocol": (
            "wechat_draft_https_v1" if mode == "https" else "wechat_api_mock_v1")}
        if mode == "https":
            base["account_fingerprint"] = ACCOUNT
        self.media_receipt = {**base, "media_id": self.payload["thumb_media_id"], "url": self.url,
                              "status": "media_uploaded", "payload_hash": fingerprint(self.asset),
                              "media_id_kind": "wechat_permanent"}
        if mode == "https":
            self.media_receipt["media_binding_version"] = "wechat-asset-metadata-v1"
        else:
            self.media_receipt["payload_hash"] = fingerprint({**self.asset, "path": "/unstored/cover.png"})
        self.insert("cover", "cover", self.asset, receipt=self.media_receipt, legacy=legacy)
        self.sql("INSERT INTO wc_api_media VALUES(?,?,?)", ("cover", "cover", canonical(self.media_receipt)))
        self.receipt = {**base, "media_id": "OpaqueNews+==" if mode == "https" else "mock-news-1",
                        "status": "draft_uploaded", "payload_hash": fingerprint(self.payload),
                        "readback": compare_draft(self.payload, self.payload)}
        self.snapshot = ({"version": "wechat-id-snapshot-v1", "ids": [], "account_fingerprint": ACCOUNT}
                         if mode == "https" else {})
        self.insert("create", "create", self.payload, snapshot=self.snapshot, receipt=self.receipt, legacy=legacy)

    def insert(self, op, kind, payload, *, state="committed", target=None, snapshot=None,
               receipt=None, attempts=1, legacy=False):
        values = [op, kind, fingerprint({"payload": payload, "target": target}), canonical(payload),
                  target, state, canonical(snapshot if snapshot is not None else {}),
                  canonical(receipt) if receipt is not None else None]
        if not legacy:
            values.append(attempts)
        self.sql("INSERT INTO wc_api_operations VALUES(" + ",".join("?" for _ in values) + ")", values)

    def issues(self, report):
        return set(report["issue_codes"]) | {code for item in report["operations"] for code in item["issue_codes"]}

    def change_receipt(self, receipt, *, operation="create", media=False):
        self.sql("UPDATE wc_api_operations SET receipt=? WHERE operation_id=?", (canonical(receipt), operation))
        if media:
            self.sql("UPDATE wc_api_media SET receipt=? WHERE operation_id=?", (canonical(receipt), operation))

    def test_current_https_journal_is_locally_valid_without_remote_claim(self):
        self.make()
        result = inspect_journal(self.path, ACCOUNT)
        self.assertTrue(result["history_valid"], result)
        self.assertEqual((result["operation_count"], result["valid_operation_count"]), (2, 2))
        self.assertEqual(result["pending_operation_count"], 0)
        self.assertEqual(result["ambiguous_operation_count"], 0)
        self.assertEqual(result["network_calls"], 0)
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["state_mutations"], 0)
        self.assertFalse(result["remote_state_verified"])
        self.assertFalse(result["safe_for_new_writes"])
        self.assertIn("unlocked_offline_snapshot_only", result["limitations"])

    def test_show_cover_pic_drift_receipt_is_valid_but_forged_drift_is_not(self):
        self.make()
        drifted = compare_draft(self.payload, {**self.payload, "show_cover_pic": 0})
        self.assertTrue(drifted["matched"])
        # The fixture payload's external anchor also surfaces as links drift.
        self.assertEqual([entry["field"] for entry in drifted["drift"]],
                         ["show_cover_pic", "links"])
        self.change_receipt({**self.receipt, "readback": drifted})
        result = inspect_journal(self.path, ACCOUNT)
        self.assertTrue(result["history_valid"], result)
        forged = compare_draft(self.payload, self.payload)
        forged["drift"] = [{"field": "show_cover_pic", "reason": "value_changed",
                            "expected": 1, "observed": 1}]
        self.change_receipt({**self.receipt, "readback": forged})
        result = inspect_journal(self.path, ACCOUNT)
        self.assertIn("readback_report_invalid", self.issues(result))

    def test_external_anchor_drift_receipt_is_valid_but_forged_count_is_not(self):
        self.make()
        # The default payload carries one external anchor; WeChat strips it
        # in readback while keeping its text (and flips the send-only flag).
        observed = {**self.payload, "show_cover_pic": 0,
                    "content": self.payload["content"].replace(
                        '<a href="https://www.python.org/">来源</a>', '来源')}
        report = compare_draft(self.payload, observed)
        self.assertTrue(report["matched"], report)
        self.assertEqual([entry["field"] for entry in report["drift"]],
                         ["show_cover_pic", "links"])
        self.assertEqual(report["drift"][1]["observed"], 0)
        self.change_receipt({**self.receipt, "readback": report})
        result = inspect_journal(self.path, ACCOUNT)
        self.assertTrue(result["history_valid"], result)
        forged = copy.deepcopy(report)
        forged["drift"][1]["expected"] = 2
        self.change_receipt({**self.receipt, "readback": forged})
        result = inspect_journal(self.path, ACCOUNT)
        self.assertIn("readback_report_invalid", self.issues(result))
        forged = copy.deepcopy(report)
        forged["drift"] = forged["drift"][:1]
        self.change_receipt({**self.receipt, "readback": forged})
        result = inspect_journal(self.path, ACCOUNT)
        self.assertIn("readback_report_invalid", self.issues(result))

    def test_current_mock_is_valid_with_explicit_unverifiable_asset_path_limitation(self):
        self.make(mode="mock")
        result = inspect_journal(self.path)
        self.assertTrue(result["history_valid"], result)
        self.assertIn("legacy_mock_media_path_hash_not_recomputable", result["limitations"])
        self.assertFalse(result["safe_for_new_writes"])

    def test_empty_current_journal_is_valid(self):
        self.make(populated=False)
        result = inspect_journal(self.path)
        self.assertTrue(result["history_valid"])
        self.assertEqual(result["operations"], [])

    def test_legacy_mock_without_attempts_is_explicitly_unverifiable(self):
        self.make(mode="mock", legacy=True)
        result = inspect_journal(self.path)
        self.assertFalse(result["history_valid"])
        self.assertIn("legacy_attempt_counts_unavailable", result["issue_codes"])
        self.assertTrue(all(item["attempts"] is None for item in result["operations"]))

    def test_missing_input_does_not_create_database_or_directory(self):
        absent = self.root / "missing" / "journal.sqlite3"
        with self.assertRaisesRegex(WorkflowError, "^journal_missing$"):
            inspect_journal(absent)
        self.assertFalse(absent.parent.exists())

    def test_corrupt_and_foreign_schema_refused(self):
        self.path.write_bytes(b"not a sqlite file")
        with self.assertRaisesRegex(WorkflowError, "^journal_read_failed$"):
            inspect_journal(self.path)
        self.path.unlink()
        self.sql("CREATE TABLE posts(id TEXT)")
        with self.assertRaisesRegex(WorkflowError, "^journal_schema_unsupported$"):
            inspect_journal(self.path)

    def test_unknown_tables_columns_views_triggers_and_versions_are_refused(self):
        changes = ["CREATE TABLE wc_api_unknown(id TEXT)",
                   "ALTER TABLE wc_api_operations ADD COLUMN extra TEXT",
                   "CREATE VIEW sample AS SELECT * FROM wc_api_meta",
                   "CREATE TRIGGER sample AFTER INSERT ON wc_api_meta BEGIN SELECT 1; END",
                   "PRAGMA user_version=1", "PRAGMA application_id=1"]
        for index, sql in enumerate(changes):
            self.path = self.root / (str(index) + ".sqlite3")
            self.make(populated=False)
            self.sql(sql)
            with self.subTest(sql=sql), self.assertRaisesRegex(WorkflowError, "^journal_schema_unsupported$"):
                inspect_journal(self.path)

    def test_symlink_leaf_parent_lock_and_sidecar_are_refused(self):
        self.make()
        link = self.root / "link.sqlite3"
        link.symlink_to(self.path)
        with self.assertRaises(WorkflowError):
            inspect_journal(link)
        linked_dir = self.root / "linked-directory"
        linked_dir.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(WorkflowError):
            inspect_journal(linked_dir / self.path.name)
        lock = Path(str(self.path) + ".api.lock")
        lock.symlink_to(self.path)
        with self.assertRaisesRegex(WorkflowError, "^journal_lock_invalid$"):
            inspect_journal(self.path)
        lock.unlink()
        Path(str(self.path) + "-wal").symlink_to(self.path)
        with self.assertRaisesRegex(WorkflowError, "^journal_sidecar_symlink$"):
            inspect_journal(self.path)

    def test_live_wal_and_even_empty_sidecars_require_stop_and_checkpoint(self):
        self.make()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO wc_api_meta VALUES('extra','memory')")
            db.commit()
            with self.assertRaisesRegex(WorkflowError, "^journal_checkpoint_required$"):
                inspect_journal(self.path)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.path) + suffix)
            sidecar.write_bytes(b"")
            with self.subTest(suffix=suffix), self.assertRaisesRegex(WorkflowError, "^journal_checkpoint_required$"):
                inspect_journal(self.path)
            sidecar.unlink()

    def test_existing_exclusive_writer_lock_fails_without_wait_or_mutation(self):
        self.make()
        lock = Path(str(self.path) + ".api.lock")
        lock.write_bytes(b"test lock")
        with lock.open("rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(WorkflowError, "^journal_writer_active$"):
                inspect_journal(self.path)
        self.assertEqual(lock.read_bytes(), b"test lock")

    def test_existing_lock_is_shared_read_only_and_no_lock_is_created(self):
        self.make()
        result = inspect_journal(self.path)
        self.assertFalse(result["snapshot_lock_present"])
        lock = Path(str(self.path) + ".api.lock")
        self.assertFalse(lock.exists())
        lock.write_bytes(b"existing")
        before = lock.stat()
        result = inspect_journal(self.path)
        self.assertTrue(result["snapshot_lock_present"])
        self.assertNotIn("unlocked_offline_snapshot_only", result["limitations"])
        after = lock.stat()
        self.assertEqual((before.st_mode, before.st_mtime_ns, before.st_size),
                         (after.st_mode, after.st_mtime_ns, after.st_size))

    def test_file_change_during_inspection_is_refused(self):
        self.make()
        from wechat_studio import wechat_journal
        original = wechat_journal._inspect

        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            os.utime(self.path, ns=(self.path.stat().st_atime_ns, self.path.stat().st_mtime_ns + 1))
            return result

        with patch.object(wechat_journal, "_inspect", side_effect=change):
            with self.assertRaisesRegex(WorkflowError, "^journal_changed$"):
                inspect_journal(self.path)

    def test_expected_account_format_mismatch_and_mock_mode_are_not_accepted(self):
        self.make()
        for invalid in ("raw-appid", "wechat-account-" + "A" * 64, True):
            with self.assertRaisesRegex(WorkflowError, "^journal_expected_account_invalid$"):
                inspect_journal(self.path, invalid)
        result = inspect_journal(self.path, "wechat-account-" + "b" * 64)
        self.assertFalse(result["history_valid"])
        self.assertIn("journal_expected_account_mismatch", result["issue_codes"])
        self.sql("DELETE FROM wc_api_meta WHERE key='contract'")
        self.sql("UPDATE wc_api_meta SET value='mock' WHERE key='mode'")
        self.sql("UPDATE wc_api_meta SET value=? WHERE key='server'", ("1" * 32,))
        result = inspect_journal(self.path, ACCOUNT)
        self.assertIn("journal_expected_account_mismatch", result["issue_codes"])

    def test_account_contract_mode_and_extra_metadata_are_checked(self):
        changes = [("server", "other-account", "journal_account_invalid"),
                   ("contract", "other-contract", "journal_contract_unrecognized"),
                   ("mode", "other-mode", "journal_mode_invalid")]
        for index, (key, value, code) in enumerate(changes):
            self.path = self.root / (str(index) + ".sqlite3")
            self.make()
            self.sql("UPDATE wc_api_meta SET value=? WHERE key=?", (value, key))
            result = inspect_journal(self.path)
            self.assertFalse(result["history_valid"])
            self.assertIn(code, result["issue_codes"])

    def test_unknown_history_is_valid_local_history_but_pending_and_ambiguous(self):
        self.make()
        self.sql("UPDATE wc_api_operations SET state='unknown',receipt=NULL WHERE operation_id='create'")
        result = inspect_journal(self.path)
        self.assertTrue(result["history_valid"], result)
        self.assertEqual(result["pending_operation_count"], 1)
        self.assertEqual(result["ambiguous_operation_count"], 1)
        self.assertFalse(next(row for row in result["operations"] if row["kind"] == "create")["acknowledged_id"])

    def test_payload_hash_target_attempt_state_and_kind_tampering_are_reported(self):
        changes = [("payload_hash", "0" * 64, "operation_payload_hash_mismatch"),
                   ("target", "Different+==", "operation_target_invalid"),
                   ("attempts", -1, "operation_attempts_invalid"),
                   ("attempts", 11, "operation_attempts_invalid"),
                   ("attempts", "bad", "operation_attempts_invalid"),
                   ("state", "other", "operation_state_invalid"),
                   ("kind", "other", "operation_kind_invalid")]
        for index, (key, value, code) in enumerate(changes):
            self.path = self.root / (str(index) + ".sqlite3")
            self.make()
            self.sql("UPDATE wc_api_operations SET " + key + "=? WHERE operation_id='create'", (value,))
            result = inspect_journal(self.path)
            self.assertFalse(result["history_valid"])
            self.assertIn(code, self.issues(result))

    def test_receipt_protocol_account_hash_id_and_readback_are_checked(self):
        changes = [{"receipt_protocol": "other"}, {"account_fingerprint": "other"},
                   {"payload_hash": "0" * 64}, {"media_id": "http://unsafe.example/"},
                   {"readback": None}, {"simulation": True}]
        self.make()
        for change in changes:
            self.change_receipt({**self.receipt, **change})
            result = inspect_journal(self.path)
            self.assertFalse(result["history_valid"], change)

    def test_readback_expected_hash_and_statistics_tampering_are_detected(self):
        self.make()
        changed = copy.deepcopy(self.receipt)
        changed["readback"]["hashes"]["expected_body"] = "0" * 64
        self.change_receipt(changed)
        self.assertIn("readback_hash_mismatch", self.issues(inspect_journal(self.path)))
        changed = copy.deepcopy(self.receipt)
        changed["readback"]["statistics"]["expected"]["images"] = 0
        self.change_receipt(changed)
        self.assertIn("readback_statistics_invalid", self.issues(inspect_journal(self.path)))

    def test_known_create_ack_must_be_new_against_its_snapshot(self):
        self.make()
        self.snapshot["ids"] = [self.receipt["media_id"]]
        self.sql("UPDATE wc_api_operations SET before_snapshot=? WHERE operation_id='create'", (canonical(self.snapshot),))
        result = inspect_journal(self.path)
        self.assertFalse(result["history_valid"])
        self.assertIn("create_ack_preexisting_id", self.issues(result))

    def test_missing_or_unknown_snapshot_version_is_not_claimed_verified(self):
        self.make()
        for raw in (None, canonical({**self.snapshot, "version": "old-version"})):
            self.sql("UPDATE wc_api_operations SET before_snapshot=? WHERE operation_id='create'", (raw,))
            self.assertFalse(inspect_journal(self.path)["history_valid"])

    def test_update_target_and_full_normalized_baseline_are_checked(self):
        self.make()
        baseline = {"version": "wechat-id-snapshot-v1", "ids": [self.receipt["media_id"]],
                    "before_hash": fingerprint(self.payload), "before_normalized_hash": compare_draft(
                        self.payload, self.payload)["hashes"]["expected_normalized"],
                    "before_normalization_version": READBACK_VERSION, "account_fingerprint": ACCOUNT}
        self.insert("update", "update", self.payload, target=self.receipt["media_id"], snapshot=baseline,
                    receipt=self.receipt)
        self.assertTrue(inspect_journal(self.path)["history_valid"])
        baseline.pop("before_normalized_hash")
        self.sql("UPDATE wc_api_operations SET before_snapshot=? WHERE operation_id='update'", (canonical(baseline),))
        self.assertFalse(inspect_journal(self.path)["history_valid"])

    def test_media_table_orphans_missing_and_receipt_drift_are_detected(self):
        self.make()
        self.sql("INSERT INTO wc_api_media VALUES('orphan','cover',?)", (canonical(self.media_receipt),))
        self.assertIn("orphan_media_table_rows", self.issues(inspect_journal(self.path)))
        self.sql("DELETE FROM wc_api_media WHERE operation_id='orphan'")
        self.sql("UPDATE wc_api_media SET receipt=? WHERE operation_id='cover'",
                 (canonical({**self.media_receipt, "url": None}),))
        self.assertIn("media_table_receipt_mismatch", self.issues(inspect_journal(self.path)))
        self.sql("DELETE FROM wc_api_media")
        self.assertIn("media_table_receipt_mismatch", self.issues(inspect_journal(self.path)))

    def test_new_media_metadata_binding_is_required_and_recomputed(self):
        self.make()
        old = {key: value for key, value in self.media_receipt.items() if key != "media_binding_version"}
        self.change_receipt(old, operation="cover", media=True)
        self.assertIn("legacy_media_binding_unverifiable", self.issues(inspect_journal(self.path)))
        wrong = {**self.media_receipt, "payload_hash": "0" * 64}
        self.change_receipt(wrong, operation="cover", media=True)
        self.assertIn("media_metadata_hash_mismatch", self.issues(inspect_journal(self.path)))

    def test_actual_memory_wire_unknown_and_human_confirmation_match_inspected_history(self):
        from tests.helpers import fixture
        from tests.wechat_wire_fixture import ADD, MemoryWechat, memory_wechat
        from wechat_studio.adapter import ResultUnknown
        from wechat_studio.wechat_api import WechatAPIAdapter
        from wechat_studio.wechat_connection import connection_profile
        from wechat_studio.wechat_http import WechatHTTPS
        from wechat_studio.wechat_tokens import TokenManager, WechatCredentials, account_fingerprint

        account = account_fingerprint("MEMORY_JOURNAL_ACCOUNT")
        transport = WechatHTTPS(account, allow_network=True)
        tokens = TokenManager(transport, lambda: WechatCredentials("MEMORY_JOURNAL_ACCOUNT", "MEMORY_ONLY_SECRET"),
                              allow_credentials=True)
        profile = connection_profile()
        profile.update({"account_fingerprint": account,
                        "account_permissions_confirmed": True, "api_contract_confirmed": True,
                        "network_access_confirmed": True, "credential_access_confirmed": True,
                        "capabilities": {key: True for key in profile["capabilities"]}})
        adapter = WechatAPIAdapter(self.path, transport=transport, token_manager=tokens, access_profile=profile)
        article = fixture(self.root)
        asset = {**article["assets"][0], "path": str(self.root / "cover.png")}
        server = MemoryWechat()
        with memory_wechat(server):
            cover = adapter.upload_cover(asset, "cover")
            payload = {**self.payload, "thumb_media_id": cover["media_id"], "content": "<p>离线回读核对。</p>"}
            server.fault(ADD, "unknown_after")
            with self.assertRaises(ResultUnknown):
                adapter.create_draft(payload, "create")
            pending = inspect_journal(self.path, account)
            self.assertTrue(pending["history_valid"], pending)
            self.assertEqual(pending["pending_operation_count"], 1)
            candidate = adapter.find_operation("create")["candidates"][0]["media_id"]
            adapter.confirm_unknown_draft("create", candidate, {
                "reviewer": "内存测试人工核对", "confirmed": True, "account_fingerprint": account,
                "expected_payload_hash": adapter._row("create")["payload_hash"]})
        result = inspect_journal(self.path, account)
        self.assertTrue(result["history_valid"], result)
        self.assertEqual(result["pending_operation_count"], 0)
        self.assertTrue(result["snapshot_lock_present"])
        with closing(sqlite3.connect(self.path)) as db:
            raw = db.execute("SELECT receipt FROM wc_api_operations WHERE operation_id='create'").fetchone()[0]
        receipt = json.loads(raw)
        receipt["human_confirmation"]["confirmed_at"] = "2026-10-19T12:00:00"
        self.change_receipt(receipt)
        result = inspect_journal(self.path, account)
        self.assertFalse(result["history_valid"])
        self.assertIn("human_confirmation_time_invalid", self.issues(result))

    def test_media_receipt_opaque_id_url_and_fixed_schema_are_checked(self):
        self.make()
        for change in ({"media_id": "http://unsafe.example/"}, {"url": "https://evil.mmbiz.qpic.cn/image"},
                       {"extra": "unexpected"}, {"media_id_kind": "other"}):
            self.change_receipt({**self.media_receipt, **change}, operation="cover", media=True)
            self.assertFalse(inspect_journal(self.path)["history_valid"], change)

    def test_duplicate_json_keys_nonfinite_and_embedded_credentials_are_not_echoed(self):
        self.make()
        for raw in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":{"AccessToken":"MEMORY_PRIVATE_VALUE"}}'):
            self.sql("UPDATE wc_api_operations SET payload=? WHERE operation_id='create'", (raw,))
            result = inspect_journal(self.path)
            self.assertFalse(result["history_valid"])
            self.assertIn("operation_record_invalid", self.issues(result))
            self.assertNotIn("MEMORY_PRIVATE_VALUE", json.dumps(result))

    def test_result_contains_only_safe_refs_codes_counts_and_never_raw_content(self):
        self.make()
        result = inspect_journal(self.path)
        serialized = json.dumps(result, ensure_ascii=False)
        for hidden in ("本地文档核对", self.url, "OpaqueNews+==", "OpaqueCover+==", str(self.path),
                       "真实接口没有在本测试运行", "cover.png"):
            self.assertNotIn(hidden, serialized)
        self.assertTrue(all(re.fullmatch(r"op-[a-f0-9]{20}", row["operation_ref"]) for row in result["operations"]))

    def test_no_file_bytes_permissions_sidecars_network_or_constructor_changes(self):
        self.make()
        before = {path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
                  for path in self.root.iterdir()}
        with patch("socket.socket", side_effect=AssertionError("network forbidden")), \
             patch("socket.getaddrinfo", side_effect=AssertionError("network forbidden")), \
             patch("wechat_studio.wechat_api.WechatAPIAdapter.__init__", side_effect=AssertionError("adapter forbidden")), \
             patch("wechat_studio.wechat_tokens.TokenManager.__init__", side_effect=AssertionError("token forbidden")):
            result = inspect_journal(self.path)
        after = {path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
                 for path in self.root.iterdir()}
        self.assertEqual(before, after)
        self.assertTrue(result["history_valid"])


if __name__ == "__main__":
    unittest.main()
