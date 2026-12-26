import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wechat_studio.cli import main
from wechat_studio.feedback import import_feedback, recommendations
from wechat_studio.safety import WorkflowError, https_url, screen_secrets
from wechat_studio.sources import fetch_original
from wechat_studio.workflow import Workflow
from tests.helpers import NOW, config, fixture


class FeedbackSourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.w = Workflow(self.root/'state.sqlite3', config(), clock=lambda: NOW)
        self.w.prepare(fixture(self.root), self.root, self.root/'preview')
        self.row = {'id': 'metric-1', 'article_id': 'test-article', 'scope': 'article',
                    'observed_at': '2026-10-19T04:00:00+00:00',
                    'period_start': '2026-10-18T00:00:00+00:00',
                    'period_end': '2026-10-19T00:00:00+00:00',
                    'measurement_method': 'operator_export', 'platform_article_id': 'manual-article',
                    'definitions': {'reads': '平台图文阅读次数；非去重人数'},
                    'reads': 100, 'simulation': False}

    def tearDown(self):
        self.w.close()
        self.temp.cleanup()

    def test_missing_values_remain_null_and_feedback_is_idempotent(self):
        result = import_feedback(self.w.store, self.row, now=NOW)
        self.assertIsNone(result['shares'])
        self.assertIsNone(result['article_follows_attributed'])
        self.assertIsNone(result['account_follows_delta'])
        import_feedback(self.w.store, self.row, now=NOW)
        rec = recommendations(self.w.store, self.w.cfg, now=NOW)
        self.assertEqual(rec['article_samples'], 1)
        self.assertEqual(rec['status'], 'collecting')
        self.assertFalse(rec['configuration_changed'])
        self.row['id'] = 'second-observation'
        import_feedback(self.w.store, self.row, now=NOW)
        self.assertEqual(recommendations(self.w.store, self.w.cfg, now=NOW)['article_samples'], 1)

    def test_account_delta_not_attributed(self):
        self.row['account_follows_delta'] = 1
        self.row['definitions']['account_follows_delta'] = '账号关注净变化'
        with self.assertRaisesRegex(WorkflowError, 'account_change_not_article_attribution'):
            import_feedback(self.w.store, self.row, now=NOW)
        self.row.update(scope='account', article_id=None, reads=None)
        result = import_feedback(self.w.store, self.row, now=NOW)
        self.assertEqual(result['account_follows_delta'], 1)
        self.assertEqual(recommendations(self.w.store, self.w.cfg, now=NOW)['article_samples'], 0)

    def test_all_missing_metrics_do_not_count_as_samples(self):
        self.row['reads'] = None
        import_feedback(self.w.store, self.row, now=NOW)
        result = recommendations(self.w.store, self.w.cfg, now=NOW)
        self.assertEqual(result['article_samples'], 0)
        self.assertEqual(result['status'], 'collecting')

    def test_sample_threshold_requires_comparable_windows(self):
        for i in range(20):
            article = fixture(self.root)
            article['id'] = 'observed-' + str(i)
            self.w.store.create(article, 'unique-' + str(i), self.w.day(), 100)
            row = {**self.row, 'id': 'metric-' + str(i), 'article_id': article['id'],
                   'platform_article_id': 'platform-' + str(i)}
            if i >= 10:
                row['period_start'] = '2026-10-17T00:00:00+00:00'
            import_feedback(self.w.store, row, now=NOW)
        result = recommendations(self.w.store, self.w.cfg, now=NOW)
        self.assertEqual(result['article_samples'], 20)
        self.assertEqual(result['largest_comparable_group'], 10)
        self.assertEqual(result['status'], 'collecting')
        self.assertFalse(result['automatic_adjustment'])

    def test_attribution_and_definition_and_identity_required(self):
        for key, value, expected in [('article_follows_attributed', 2, 'metric_definition_required'),
                                     ('reads', -2, 'invalid_metric_value'),
                                     ('simulation', True, 'real_metric_identity_required')]:
            with self.subTest(key=key):
                row = {**self.row, key: value}
                with self.assertRaisesRegex(WorkflowError, expected):
                    import_feedback(self.w.store, row, now=NOW)
        self.row['article_follows_attributed'] = 1
        self.row['definitions']['article_follows_attributed'] = '经平台明确归因关注'
        with self.assertRaisesRegex(WorkflowError, 'attribution_unconfirmed'):
            import_feedback(self.w.store, self.row, now=NOW)

    def test_source_policy_no_network_by_default(self):
        for url in ('http://example.com', 'https://127.0.0.1/a', 'https://169.254.169.254/a',
                    'https://10.0.0.1/a', 'https://foo.local/a',
                    'https://example.com/a?access_token=hello', 'https://user:pw@example.com'):
            with self.subTest(url=url):
                with self.assertRaises(WorkflowError):
                    https_url(url)
        with patch('wechat_studio.http_reader.socket.getaddrinfo') as dns:
            with self.assertRaises(WorkflowError):
                fetch_original('https://example.com/', [])
            dns.assert_not_called()

    def test_private_dns_blocked(self):
        with patch('wechat_studio.http_reader.socket.getaddrinfo',
                   return_value=[(2, 1, 6, '', ('127.0.0.1', 443))]):
            with self.assertRaisesRegex(WorkflowError, 'private_destination'):
                fetch_original('https://example.com/', ['example.com'])

    def test_credential_screen(self):
        for value in ({'appsecret': 'no'}, 'Authorization: Bearer bad-value',
                      'https://example.com?access_token=should-never-log'):
            with self.assertRaises(WorkflowError):
                screen_secrets(value)


class FeedbackCliTests(unittest.TestCase):
    def test_input_mismatch_is_refused_before_state_is_created(self):
        # recommend used to ignore --input silently (a nonexistent file
        # still exited 0 after creating the state store); import without
        # --input likewise created the store before refusing.
        cases = [
            (['feedback', 'recommend', '--input', 'missing.json'],
             'feedback_input_only_for_import'),
            (['feedback', 'import'], 'feedback_input_required'),
        ]
        with tempfile.TemporaryDirectory() as temp:
            for index, (argv, error) in enumerate(cases):
                with self.subTest(argv=argv):
                    state_dir = Path(temp) / f'refuse-{index}'
                    out = io.StringIO()
                    with redirect_stdout(out):
                        code = main(['--state', str(state_dir / 'wechat.sqlite3')] + argv)
                    self.assertEqual(code, 2)
                    self.assertEqual(json.loads(out.getvalue()), {'error': error})
                    self.assertFalse(state_dir.exists())


if __name__ == '__main__':
    unittest.main()
