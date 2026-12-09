import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from wechat_studio.adapter import MockWechatAdapter
from wechat_studio.editorial import CHECKLIST
from wechat_studio.safety import WorkflowError
from wechat_studio.workflow import Workflow, upload_lock
from tests.helpers import NOW, config, fixture


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.remote = self.root/'mock.sqlite3'
        self.w = Workflow(self.root/'state.sqlite3', config(upload_enabled=True),
                          clock=lambda: NOW, adapter=MockWechatAdapter(self.remote))
        self.article = fixture(self.root)
        self.w.prepare(self.article, self.root, self.root/'preview')
        self.w.approve(self.article['id'], '独立审核者', {k: True for k in CHECKLIST})

    def tearDown(self):
        self.w.close()
        self.tmp.cleanup()

    def count(self):
        with closing(sqlite3.connect(self.remote)) as db:
            return db.execute('SELECT count(*) FROM mock_drafts').fetchone()[0]

    def upload(self):
        return self.w.upload(self.article['id'], confirmed=True)

    def test_complete_pipeline_is_mock_and_idempotent(self):
        row = self.upload()
        self.assertEqual(row['state'], 'draft_uploaded', row)
        self.assertTrue(row['receipt']['simulation'])
        self.assertEqual(self.count(), 1)
        self.upload()
        self.assertEqual(self.count(), 1)
        draft = self.w.adapter.get_draft(row['receipt']['media_id'])
        self.assertNotIn('data:image', draft['payload']['content'])
        self.assertIn('mock-media://', draft['payload']['content'])
        self.assertNotIn(str(self.root), str(draft))
        self.assertEqual(self.w.status()['actual_publications'], 0)

    def test_unknown_after_commit_reconciles_without_duplicate(self):
        self.w.adapter = MockWechatAdapter(self.remote, scenario='unknown_after_commit')
        row = self.upload()
        self.assertEqual(row['state'], 'draft_uploaded', row)
        self.assertEqual(self.count(), 1)
        self.w.adapter = MockWechatAdapter(self.remote)
        self.upload()
        self.assertEqual(self.count(), 1)

    def test_unknown_before_commit_survives_restart_and_does_not_retry(self):
        self.w.adapter = MockWechatAdapter(self.remote, scenario='unknown_before_commit')
        self.assertEqual(self.upload()['state'], 'upload_unknown')
        attempts = self.w.store.db.execute('SELECT sum(attempts) FROM wc_operations').fetchone()[0]
        self.w.adapter = MockWechatAdapter(self.remote)
        self.assertEqual(self.upload()['state'], 'upload_unknown')
        self.assertEqual(self.count(), 0)
        self.assertEqual(attempts,
                         self.w.store.db.execute('SELECT sum(attempts) FROM wc_operations').fetchone()[0])

    def test_token_expiry_and_explicit_recovery(self):
        self.w.adapter = MockWechatAdapter(self.remote, scenario='token_expired')
        self.assertEqual(self.upload()['state'], 'token_expired')
        self.assertEqual(self.count(), 0)
        self.w.adapter = MockWechatAdapter(self.remote)
        self.assertEqual(self.upload()['state'], 'draft_uploaded')
        self.assertEqual(self.count(), 1)

    def test_known_failure_reconciled_and_retry_bounded(self):
        self.w.adapter = MockWechatAdapter(self.remote, scenario='failure')
        for _ in range(3):
            self.assertEqual(self.upload()['state'], 'upload_failed')
        last = self.upload()
        self.assertEqual(last['reason'], 'upload_retry_limit')
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.w.store.db.execute('SELECT sum(attempts) FROM wc_operations').fetchone()[0], 3)

    def test_upload_lock_prevents_concurrent_reconciliation(self):
        with upload_lock(self.w.store.path):
            with self.assertRaisesRegex(WorkflowError, 'upload_in_progress'):
                self.upload()
        self.assertEqual(self.upload()['state'], 'draft_uploaded')


if __name__ == '__main__':
    unittest.main()
