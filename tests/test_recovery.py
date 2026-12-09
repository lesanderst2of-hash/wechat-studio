import copy
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.adapter import MockWechatAdapter
from wechat_studio.editorial import CHECKLIST
from wechat_studio.safety import WorkflowError
from wechat_studio.store import Store
from wechat_studio.workflow import Workflow


ROOT = Path(__file__).resolve().parents[1]
CHILD = r'''
import copy, json, os, sys
from pathlib import Path
from tests.helpers import NOW, config
from wechat_studio.safety import WorkflowError
from wechat_studio.workflow import Workflow, MockComposer
import wechat_studio.workflow as workflow

root, action = Path(sys.argv[1]), sys.argv[2]
article = json.loads((root / "article.json").read_text())
if action == "crash_candidate":
    MockComposer.compose = lambda self, article: os._exit(77)
elif action == "crash_drafted":
    workflow.review_article = lambda *args, **kwargs: os._exit(78)
elif action == "hold":
    def compose(self, article):
        print("READY", flush=True)
        sys.stdin.readline()
        return copy.deepcopy(article)
    MockComposer.compose = compose
work = Workflow(root / "state.sqlite3", config(), clock=lambda: NOW)
try:
    row = work.prepare(article, root, root / "preview")
    print(json.dumps({"state": row["state"]}), flush=True)
except WorkflowError as error:
    print(json.dumps({"error": error.code}), flush=True)
    sys.exit(2)
finally:
    work.close()
'''


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.article = fixture(self.root)
        (self.root / "article.json").write_text(json.dumps(self.article), encoding="utf-8")
        self.state = self.root / "state.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def child(self, action, *, running=False):
        args = [sys.executable, "-c", CHILD, str(self.root), action]
        options = dict(cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                       text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if running:
            return subprocess.Popen(args, stdin=subprocess.PIPE, **options)
        return subprocess.run(args, timeout=15, check=False, **options)

    def work(self, **updates):
        return Workflow(self.state, config(**updates), clock=lambda: NOW)

    def test_real_process_exit_recovers_candidate_without_releasing_unknown_cost(self):
        self.assertEqual(self.child("crash_candidate").returncode, 77)
        work = self.work()
        try:
            self.assertEqual(work.store.get(self.article["id"])["state"], "candidate")
            recovered = work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual(recovered["state"], "awaiting_approval")
            costs = work.store.costs()
            self.assertEqual([r["state"] for r in costs["calls"]],
                             ["reserved", "complete", "complete"])
            self.assertEqual(costs["calls"][0]["actual_micros"], None)
            self.assertAlmostEqual(costs["simulated_reserved_usd"], .025)
            self.assertEqual(costs["actual_paid_usd"], 0)
            self.assertEqual(len(work.store.all()), 1)
        finally:
            work.close()

    def test_real_process_exit_recovers_drafted_checkpoint(self):
        self.assertEqual(self.child("crash_drafted").returncode, 78)
        work = self.work()
        try:
            self.assertEqual(work.store.get(self.article["id"])["state"], "drafted")
            with patch("wechat_studio.workflow.MockComposer.compose",
                       side_effect=AssertionError("Drafted recovery must not compose again")):
                row = work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual(row["state"], "awaiting_approval")
            calls = work.store.costs()["calls"]
            self.assertEqual([r["stage"] for r in calls],
                             ["compose_mock", "review_rules", "review_rules"])
            self.assertEqual(calls[1]["state"], "reserved")
        finally:
            work.close()

    def test_real_concurrent_prepare_cannot_resume_a_running_task(self):
        first = self.child("hold", running=True)
        try:
            self.assertTrue(select.select([first.stdout], [], [], 10)[0],
                            "First worker did not reach composition")
            self.assertEqual(first.stdout.readline().strip(), "READY")
            second = self.child("normal")
            self.assertEqual(second.returncode, 2, second.stderr)
            self.assertEqual(json.loads(second.stdout)["error"], "prepare_in_progress")
            stdout, stderr = first.communicate(input="\n", timeout=15)
            self.assertEqual(first.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout)["state"], "awaiting_approval")
        finally:
            if first.poll() is None:
                first.kill()
                first.communicate(timeout=5)
        work = self.work()
        try:
            self.assertEqual(len(work.store.all()), 1)
            self.assertEqual(len(work.store.costs()["calls"]), 2)
        finally:
            work.close()

    def test_crash_replay_keeps_attempt_limit_and_budget(self):
        for _ in range(3):
            self.assertEqual(self.child("crash_candidate").returncode, 77)
        work = self.work()
        try:
            row = work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual((row["state"], row["reason"]), ("skipped", "retry_limit"))
            self.assertEqual(len(work.store.costs()["calls"]), 3)
            self.assertTrue(all(r["state"] == "reserved" for r in work.store.costs()["calls"]))
        finally:
            work.close()

    def test_unresolved_cost_still_blocks_recovery_when_budget_is_too_small(self):
        self.assertEqual(self.child("crash_candidate").returncode, 77)
        work = self.work(budget={"per_article_usd": .015})
        try:
            row = work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual(row["reason"], "article_budget_exhausted")
            self.assertEqual(len(work.store.costs()["calls"]), 1)
            self.assertEqual(work.store.costs()["calls"][0]["state"], "reserved")
        finally:
            work.close()

    def test_budget_retry_is_explicit_and_does_not_create_another_candidate(self):
        work = self.work(budget={"per_article_usd": .005})
        try:
            row = work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual(row["reason"], "article_budget_exhausted")
            work.cfg["budget"]["per_article_usd"] = .1
            self.assertEqual(work.prepare(self.article, self.root, self.root / "preview")["state"],
                             "skipped")
            with self.assertRaisesRegex(WorkflowError, "explicit_prepare_retry_confirmation_required"):
                work.retry_prepare(self.article["id"], self.root / "preview")
            row = work.retry_prepare(self.article["id"], self.root / "preview", confirmed=True)
            self.assertEqual(row["state"], "awaiting_approval")
            self.assertEqual(len(work.store.all()), 1)
            self.assertEqual(len(work.store.costs()["calls"]), 2)
        finally:
            work.close()

    def test_retry_after_review_budget_failure_preserves_composition_cost(self):
        work = self.work(budget={"per_article_usd": .012})
        try:
            row = work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual(row["reason"], "article_budget_exhausted")
            work.cfg["budget"]["per_article_usd"] = .1
            row = work.retry_prepare(self.article["id"], self.root / "preview", confirmed=True)
            self.assertEqual(row["state"], "awaiting_approval")
            self.assertEqual([r["stage"] for r in work.store.costs()["calls"]],
                             ["compose_mock", "review_rules"])
        finally:
            work.close()

    def test_local_render_failure_requires_explicit_retry_and_keeps_spend(self):
        work = self.work()
        try:
            with patch("wechat_studio.rendering.render_article", side_effect=OSError("local disk error")):
                with self.assertRaisesRegex(WorkflowError, "local_generation_failed"):
                    work.prepare(self.article, self.root, self.root / "preview")
            self.assertEqual(work.store.get(self.article["id"])["state"], "skipped")
            self.assertEqual(work.prepare(self.article, self.root, self.root / "preview")["state"],
                             "skipped")
            row = work.retry_prepare(self.article["id"], self.root / "preview", confirmed=True)
            self.assertEqual(row["state"], "awaiting_approval")
            self.assertAlmostEqual(work.store.costs()["simulated_reserved_usd"], .020)
            self.assertEqual(work.store.costs()["actual_paid_usd"], 0)
        finally:
            work.close()

    def test_retry_cannot_reopen_review_rejection_approval_or_upload(self):
        work = self.work()
        try:
            work.prepare(self.article, self.root, self.root / "preview")
            for state in ("review_failed", "awaiting_approval", "approved", "upload_unknown",
                          "draft_uploaded", "token_expired"):
                work.store.change(self.article["id"], state)
                with self.subTest(state=state):
                    with self.assertRaisesRegex(WorkflowError, "prepare_retry_not_allowed"):
                        work.retry_prepare(self.article["id"], self.root / "preview", confirmed=True)
        finally:
            work.close()

    def test_unknown_schema_does_not_change_bytes_or_permissions_and_closes_connection(self):
        path = self.root / "future.sqlite3"
        db = sqlite3.connect(path, isolation_level=None)
        db.execute("CREATE TABLE wc_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        db.execute("INSERT INTO wc_meta VALUES('schema','2')")
        db.close()
        path.chmod(0o640)
        before, mode = path.read_bytes(), path.stat().st_mode
        connection = sqlite3.connect(path, isolation_level=None)
        with patch("wechat_studio.store.sqlite3.connect", return_value=connection):
            with self.assertRaisesRegex(WorkflowError, "unknown_schema"):
                Store(path)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mode, mode)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_schema_initialization_failure_rolls_back_ddl_and_closes_connection(self):
        path = self.root / "broken.sqlite3"
        connection = sqlite3.connect(path, isolation_level=None)
        with patch("wechat_studio.store.sqlite3.connect", return_value=connection), \
             patch("wechat_studio.store.SCHEMA", "CREATE TABLE wc_first(id); INVALID SQL;"):
            with self.assertRaises(sqlite3.OperationalError):
                Store(path)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        with closing(sqlite3.connect(path)) as check:
            self.assertEqual(check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_default_mock_remote_is_isolated_even_for_same_stem_states(self):
        paths = [self.root / "same.db", self.root / "same.sqlite3"]
        remotes = []
        for index, path in enumerate(paths):
            work = Workflow(path, config(upload_enabled=True), clock=lambda: NOW)
            try:
                work.prepare(copy.deepcopy(self.article), self.root, self.root / f"preview-{index}")
                work.approve(self.article["id"], "独立审核者", {k: True for k in CHECKLIST})
                self.assertEqual(work.upload(self.article["id"], confirmed=True)["state"],
                                 "draft_uploaded")
                remotes.append(work.adapter.path)
            finally:
                work.close()
        self.assertNotEqual(*remotes)
        self.assertEqual(remotes, [p.with_name(p.name + ".mock.sqlite3") for p in paths])
        for remote in remotes:
            with closing(sqlite3.connect(remote)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM mock_drafts").fetchone()[0], 1)

    def test_legacy_history_requires_manual_reconciliation_before_new_remote(self):
        legacy = self.root / "wechat-mock.sqlite3"
        MockWechatAdapter(legacy)
        work = self.work(upload_enabled=True)
        try:
            work.prepare(self.article, self.root, self.root / "preview")
            work.approve(self.article["id"], "独立审核者", {k: True for k in CHECKLIST})
            work.store.db.execute("INSERT INTO wc_operations(id,article_id,kind,payload_hash,state,attempts,receipt,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                                  ("old", self.article["id"], "create_draft", "hash", "unknown", 1,
                                   None, NOW.isoformat()))
            before = legacy.read_bytes()
            row = work.upload(self.article["id"], confirmed=True)
            self.assertEqual(row["reason"], "legacy_mock_reconciliation_required")
            self.assertFalse(self.state.with_name(self.state.name + ".mock.sqlite3").exists())
            self.assertEqual(legacy.read_bytes(), before)
        finally:
            work.close()

    def test_new_state_does_not_share_unrelated_legacy_mock(self):
        legacy = self.root / "wechat-mock.sqlite3"
        MockWechatAdapter(legacy)
        before = legacy.read_bytes()
        work = self.work(upload_enabled=True)
        try:
            work.prepare(self.article, self.root, self.root / "preview")
            work.approve(self.article["id"], "独立审核者", {k: True for k in CHECKLIST})
            self.assertEqual(work.upload(self.article["id"], confirmed=True)["state"], "draft_uploaded")
            self.assertNotEqual(work.adapter.path, legacy)
            self.assertEqual(legacy.read_bytes(), before)
        finally:
            work.close()

    def approve_default(self):
        work = self.work(upload_enabled=True)
        work.prepare(self.article, self.root, self.root / "preview")
        work.approve(self.article["id"], "独立审核者", {k: True for k in CHECKLIST})
        return work

    def test_reconcile_recovers_remote_commit_after_content_and_preview_are_deleted(self):
        work = self.approve_default()
        original = work._record_operation

        def crash_after_commit(operation_id, state, receipt=None):
            kind = work.store.db.execute("SELECT kind FROM wc_operations WHERE id=?",
                                         (operation_id,)).fetchone()[0]
            if kind == "create_draft" and state == "complete":
                raise SystemExit("simulated crash after remote commit")
            original(operation_id, state, receipt)

        try:
            with patch.object(work, "_record_operation", side_effect=crash_after_commit):
                with self.assertRaises(SystemExit):
                    work.upload(self.article["id"], confirmed=True)
            self.assertEqual(work.store.get(self.article["id"])["state"], "uploading")
        finally:
            work.close()
        (self.root / "cover.png").unlink()
        shutil.rmtree(self.root / "preview")
        work = self.work(upload_enabled=False)
        work.clock = lambda: NOW + timedelta(days=15)
        try:
            remote = self.state.with_name(self.state.name + ".mock.sqlite3")
            with patch.object(MockWechatAdapter, "upload_media", side_effect=AssertionError("write")), \
                 patch.object(MockWechatAdapter, "create_draft", side_effect=AssertionError("write")), \
                 patch.object(MockWechatAdapter, "update_draft", side_effect=AssertionError("write")):
                result = work.reconcile(self.article["id"])
            self.assertTrue(result["confirmed"])
            self.assertEqual(result["state"], "draft_uploaded")
            self.assertEqual(result["unresolved"], 0)
            self.assertEqual(result["delivery_writes"], 0)
            self.assertEqual(work.store.get(self.article["id"])["receipt"], result["receipt"])
            with closing(sqlite3.connect(remote)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM mock_drafts").fetchone()[0], 1)
        finally:
            work.close()

    def test_reconcile_unknown_never_retries_a_write(self):
        work = self.approve_default()
        try:
            work._adapter().scenario = "unknown_before_commit"
            self.assertEqual(work.upload(self.article["id"], confirmed=True)["state"], "upload_unknown")
            attempts = work.store.db.execute("SELECT sum(attempts) FROM wc_operations").fetchone()[0]
        finally:
            work.close()
        work = self.work()
        try:
            with patch.object(MockWechatAdapter, "upload_media", side_effect=AssertionError("write")), \
                 patch.object(MockWechatAdapter, "create_draft", side_effect=AssertionError("write")):
                result = work.reconcile(self.article["id"])
                repeated = work.reconcile(self.article["id"])
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["unresolved"], 1)
            self.assertEqual(repeated["delivery_writes"], 0)
            self.assertEqual(result["operations"][0]["status"], "unknown")
            self.assertEqual(attempts,
                             work.store.db.execute("SELECT sum(attempts) FROM wc_operations").fetchone()[0])
            with closing(sqlite3.connect(work.adapter.path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM mock_drafts").fetchone()[0], 0)
        finally:
            work.close()

    def test_missing_remote_history_is_not_recreated_even_for_cached_adapter(self):
        work = self.approve_default()
        try:
            remote = work._adapter().path
            work.adapter.scenario = "failure"
            self.assertEqual(work.upload(self.article["id"], confirmed=True)["state"], "upload_failed")
            remote.unlink()
            result = work.reconcile(self.article["id"])
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["reason"], "mock_remote_history_missing")
            self.assertEqual(result["unresolved"], 1)
            self.assertFalse(remote.exists())
            self.assertEqual(work.upload(self.article["id"], confirmed=True)["reason"],
                             "mock_remote_history_missing")
            self.assertFalse(remote.exists())
        finally:
            work.close()

    def test_reconcile_absent_operation_does_not_upload(self):
        work = self.approve_default()
        try:
            work._adapter().scenario = "failure"
            work.upload(self.article["id"], confirmed=True)
            work.cfg["upload_enabled"] = False
            with patch.object(MockWechatAdapter, "upload_media", side_effect=AssertionError("write")), \
                 patch.object(MockWechatAdapter, "create_draft", side_effect=AssertionError("write")):
                result = work.reconcile(self.article["id"])
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["operations"][0]["status"], "absent")
            self.assertEqual(result["delivery_writes"], 0)
            self.assertEqual(result["unresolved"], 1)
        finally:
            work.close()

    def test_reconcile_rejects_invalid_receipts_and_uses_upload_lock(self):
        from wechat_studio.workflow import upload_lock

        work = self.approve_default()
        try:
            work._adapter().scenario = "failure"
            work.upload(self.article["id"], confirmed=True)
            with upload_lock(self.state):
                with self.assertRaisesRegex(WorkflowError, "upload_in_progress"):
                    work.reconcile(self.article["id"])
            with patch.object(work.adapter, "find_operation", return_value={
                    "status": "found", "receipt": {"status": "draft_uploaded", "simulation": False}}):
                result = work.reconcile(self.article["id"])
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["operations"][0]["reason"], "invalid_reconciliation_receipt")
        finally:
            work.close()

    def test_reconcile_without_operations_does_not_create_a_mock_remote(self):
        work = self.work()
        try:
            work.prepare(self.article, self.root, self.root / "preview")
            result = work.reconcile(self.article["id"])
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["operations"], [])
            self.assertEqual(result["delivery_writes"], 0)
            self.assertFalse(self.state.with_name(self.state.name + ".mock.sqlite3").exists())
        finally:
            work.close()

    def test_reconcile_requires_matching_remote_draft_payload(self):
        work = self.approve_default()
        try:
            row = work.upload(self.article["id"], confirmed=True)
            self.assertEqual(row["state"], "draft_uploaded")
            original = work.adapter.get_draft

            def mismatch(media_id):
                return {**original(media_id), "payload": {"title": "Changed remote content"}}

            with patch.object(work.adapter, "get_draft", side_effect=mismatch):
                result = work.reconcile(self.article["id"])
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["unresolved"], 1)
            self.assertTrue(any(r.get("reason") == "invalid_reconciliation_receipt"
                                for r in result["operations"]))
        finally:
            work.close()


if __name__ == "__main__":
    unittest.main()
