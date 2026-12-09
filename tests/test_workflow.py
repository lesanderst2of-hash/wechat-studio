import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from wechat_studio.config import settings
from wechat_studio.editorial import CHECKLIST
from wechat_studio.safety import WorkflowError
from wechat_studio.sources import collect_snapshot, select_topic
from wechat_studio.store import Store
from wechat_studio.workflow import Workflow
from tests.helpers import NOW, config, fixture


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.article = fixture(self.root)
        self.work = Workflow(self.root/'wc.sqlite3', config(), clock=lambda: NOW)

    def tearDown(self):
        self.work.close()
        self.temp.cleanup()

    def prepare(self, article=None):
        return self.work.prepare(article or self.article, self.root, self.root/'preview')

    def approve(self):
        self.prepare()
        return self.work.approve(self.article['id'], '独立审核者', {k: True for k in CHECKLIST})

    def test_default_switches(self):
        cfg = settings()
        self.assertFalse(cfg['upload_enabled'])
        self.assertFalse(cfg['schedule_enabled'])
        self.assertFalse(cfg['paid_model_enabled'])
        self.assertEqual(cfg['daily_candidate_limit'], 5)
        self.assertEqual(cfg['budget']['daily_usd'], 1.5)
        self.assertFalse(cfg['draft_only_auto_approve'])
        for override in ({'mode': 'live'}, {'schedule_enabled': True}, {'paid_model_enabled': True}):
            with self.assertRaises(WorkflowError):
                settings(overrides=override)

    def test_prepare_dedup_and_independent_approval(self):
        row = self.prepare()
        self.assertEqual(row['state'], 'awaiting_approval', row)
        self.assertEqual(self.prepare()['id'], row['id'])
        self.assertEqual(len(self.work.store.costs()['calls']), 2)
        same = copy.deepcopy(self.article)
        same['id'] = 'different-id'
        self.assertEqual(self.prepare(same)['id'], row['id'])
        with self.assertRaises(WorkflowError):
            self.work.approve(row['id'], self.article['author'], {k: True for k in CHECKLIST})
        with self.assertRaisesRegex(WorkflowError, 'independent_reviewer_required'):
            self.work.approve(row['id'], self.article['author'] + ' ', {k: True for k in CHECKLIST})
        approved = self.approve()
        self.assertEqual(approved['state'], 'approved')
        self.assertEqual(self.work.store.costs()['actual_paid_usd'], 0)

    def test_daily_limit_and_conflict(self):
        self.work.cfg['daily_candidate_limit'] = 1
        self.prepare()
        self.article['title'] += '再看边界'
        with self.assertRaisesRegex(WorkflowError, 'candidate_id_conflict'):
            self.prepare()
        self.article['id'] = 'second'
        with self.assertRaisesRegex(WorkflowError, 'daily_candidate_limit'):
            self.prepare()

    def test_inadequate_evidence_and_reprints(self):
        self.article['sources'][0]['kind'] = 'rss_summary'
        row = self.prepare()
        self.assertEqual(row['state'], 'review_failed')
        self.assertIn('insufficient_evidence', row['review']['blockers'])
        with self.assertRaises(WorkflowError):
            self.work.approve(row['id'], '审核者', {k: True for k in CHECKLIST})

    def test_same_origin_not_independent(self):
        self.article['sources'].append({**self.article['sources'][0], 'id': 'reprint'})
        row = self.prepare()
        self.assertEqual(row['review']['independent_origin_count'], 1)
        self.assertEqual(row['review']['source_count'], 2)

    def test_quote_missing_blocks(self):
        self.article['claims'][0]['evidence_quote'] = 'A fabricated result with no source.'
        row = self.prepare()
        self.assertIn('claim_unsupported', row['review']['blockers'])

    def test_x_license_never_inherited(self):
        self.article['assets'][0]['scope'] = 'x_attachment'
        row = self.prepare()
        self.assertIn('wechat_image_authorization_required', row['review']['blockers'])

    def test_asset_hash_and_path_escape(self):
        self.article['assets'][0]['sha256'] = '0' * 64
        self.assertEqual(self.prepare()['state'], 'review_failed')
        self.article['id'] = 'escape'
        self.article['assets'][0]['path'] = '../cover.png'
        with self.assertRaisesRegex(WorkflowError, 'asset_outside_input'):
            self.prepare()

    def test_incomplete_checklist_and_high_risk(self):
        self.article['sections'][0]['paragraphs'].append('涉及投资时应交给人工进一步审核。')
        row = self.prepare()
        self.assertIn('high_risk_subject', row['review']['manual_flags'])
        with self.assertRaisesRegex(WorkflowError, 'human_checklist_incomplete'):
            self.work.approve(row['id'], '审核者', {})
        with self.assertRaisesRegex(WorkflowError, 'manual_review_required'):
            self.work.approve(row['id'], '审核者', {k: True for k in CHECKLIST})
        self.assertEqual(self.work.approve(row['id'], '审核者', {k: True for k in CHECKLIST},
                                          manual_ack=True)['state'], 'approved')

    def test_stale_product_update(self):
        self.article['category'] = 'product_updates'
        row = self.prepare()
        self.assertIn('source_evidence_invalid', row['review']['blockers'])

    def test_reverify_evidence_at_approval_and_upload(self):
        self.prepare()
        self.work.clock = lambda: NOW + timedelta(days=15)
        with self.assertRaisesRegex(WorkflowError, 'current_review_failed'):
            self.work.approve(self.article['id'], '审核者', {k: True for k in CHECKLIST})
        self.work.clock = lambda: NOW
        self.approve()
        self.work.cfg['upload_enabled'] = True
        self.work.clock = lambda: NOW + timedelta(days=15)
        with self.assertRaisesRegex(WorkflowError, 'current_review_failed'):
            self.work.upload(self.article['id'], confirmed=True)

    def test_policy_change_invalidates_approval(self):
        self.approve()
        self.work.cfg['upload_enabled'] = True
        self.work.cfg['body_min_chars'] = 21
        with self.assertRaisesRegex(WorkflowError, 'approval_policy_changed'):
            self.work.upload(self.article['id'], confirmed=True)

    def test_asset_or_preview_change_invalidates_approval(self):
        row = self.approve()
        Path(row['preview']['body_html']).write_text('<p>replaced</p>')
        with self.assertRaisesRegex(WorkflowError, 'preview_changed_after_review'):
            self.work._verify_local(self.work.store.get(row['id']))

    def test_budget_article_daily_and_retry_stop(self):
        for cfg, code in [({'per_article_usd': .005}, 'article_budget_exhausted'),
                          ({'daily_usd': .005}, 'daily_budget_exhausted')]:
            with self.subTest(cfg=cfg):
                path = self.root / (code + '.sqlite3')
                w = Workflow(path, config(budget=cfg), clock=lambda: NOW)
                row = w.prepare(self.article, self.root, self.root/code)
                self.assertEqual(row['reason'], code)
                self.assertEqual(w.store.costs()['actual_paid_usd'], 0)
                w.close()
        for _ in range(3):
            self.work.store.reserve('a', self.work.day(), 'failure', .001, self.work.cfg)
        with self.assertRaisesRegex(WorkflowError, 'retry_limit'):
            self.work.store.reserve('a', self.work.day(), 'failure', .001, self.work.cfg)

    def test_unknown_cost_reservation_retained(self):
        self.work.store.reserve('a', self.work.day(), 'unknown', .1, self.work.cfg)
        with self.assertRaisesRegex(WorkflowError, 'article_budget_exhausted'):
            self.work.store.reserve('a', self.work.day(), 'unknown', .001, self.work.cfg)

    def test_upload_disabled_and_approval_required(self):
        self.approve()
        with self.assertRaisesRegex(WorkflowError, 'explicit_upload_confirmation_required'):
            self.work.upload(self.article['id'])
        with self.assertRaisesRegex(WorkflowError, 'upload_disabled'):
            self.work.upload(self.article['id'], confirmed=True)

    def test_cross_platform_snapshot_does_not_consume(self):
        shared = [{'url': self.article['sources'][0]['url'], 'title': '结构化输出',
                   'summary': '共享素材', 'used': 1, 'evaluated_at': 'yesterday', 'status': 'posted'}]
        before = json.dumps(shared)
        self.assertEqual(collect_snapshot(self.work.store, shared, self.work.cfg)['imported'], 1)
        self.assertEqual(collect_snapshot(self.work.store, shared, self.work.cfg)['imported'], 0)
        self.assertIsNotNone(select_topic(self.work.store, self.work.cfg))
        self.assertEqual(before, json.dumps(shared))
        payload = self.work.store.db.execute('SELECT payload FROM wc_topics').fetchone()[0]
        self.assertNotIn('evaluated_at', payload)
        self.assertNotIn('used', payload)

    def test_foreign_x_database_refused_and_unchanged(self):
        path = self.root/'x.db'
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute('CREATE TABLE news(id TEXT,used INTEGER)')
                db.execute("INSERT INTO news VALUES('one',1)")
        before = path.read_bytes()
        with self.assertRaisesRegex(WorkflowError, 'foreign_database_refused'):
            Store(path)
        self.assertEqual(before, path.read_bytes())

    def test_unsafe_config_input(self):
        for cfg in ({'daily_candidate_limit': True}, {'categories': {'ai_tools': float('nan')}},
                    {'budget': {'daily_usd': -1}}, {'upload_enabled': 'true'}):
            with self.assertRaises(WorkflowError):
                settings(overrides=cfg)

    def test_concurrent_database_reservation_limit(self):
        other = Store(self.work.store.path)
        limited = {'budget': {'per_article_usd': .3, 'daily_usd': .3}}
        self.work.store.reserve('one', self.work.day(), 'test', .2, settings(overrides=limited))
        with self.assertRaisesRegex(WorkflowError, 'daily_budget_exhausted'):
            other.reserve('two', self.work.day(), 'test', .2, settings(overrides=limited))
        other.close()


if __name__ == '__main__':
    unittest.main()
