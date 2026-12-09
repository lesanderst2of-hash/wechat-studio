import contextlib
import io
import importlib.resources
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.helpers import NOW, config, fixture
from wechat_studio.cli import main
from wechat_studio.readiness import inspect_readiness


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_local_inspection_does_not_create_state_or_use_network(self):
        state = self.root / 'not-created/state.sqlite3'
        before = sorted(str(p) for p in self.root.rglob('*'))
        with patch('socket.socket', side_effect=AssertionError('network forbidden')):
            result = inspect_readiness(state=state)
        self.assertTrue(result['local_ready'], result)
        self.assertTrue(result['ready'])
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob('*')))
        self.assertEqual(result['state_mutations'], 0)
        self.assertFalse(result['credentials_read'])

    def test_packaged_collection_and_composition_are_reported_as_local_simulations(self):
        result = inspect_readiness(state=self.root/'new-state.sqlite3', target='automated')
        checks = {c['code']: c for c in result['checks']}
        for code in ('packaged_demo', 'packaged_collection', 'packaged_composition', 'local_composition'):
            self.assertEqual(checks[code]['status'], 'pass')
        self.assertIn('仅接纳模拟响应', checks['automatic_composition']['detail'])
        self.assertIn('真实价格预留与账单结算尚未启用', checks['automatic_composition']['detail'])
        self.assertIn('wechat_api_contract', result['blockers'])
        self.assertFalse(result['wechat_draft_ready'])
        self.assertFalse(result['automation_ready'])

    def test_missing_packaged_fixture_blocks_local_inspection(self):
        original = importlib.resources.files('wechat_studio')
        package = self.root/'installed-package'
        shutil.copytree(original.joinpath('resources'), package/'resources')
        paths = [('resources/collection/feeds/ollama.rss.xml', 'packaged_collection'),
                 ('resources/composition/ollama.json', 'packaged_composition')]
        for relative, code in paths:
            resource = package/relative
            saved = resource.read_bytes()
            resource.unlink()
            try:
                with patch('wechat_studio.readiness.importlib.resources.files', return_value=package):
                    result = inspect_readiness(state=self.root/'new.sqlite3')
                self.assertFalse(result['local_ready'])
                self.assertIn(code, result['blockers'])
            finally:
                resource.write_bytes(saved)

    def api_history(self, name='api-state.sqlite3'):
        from wechat_studio.editorial import CHECKLIST
        from wechat_studio.workflow import Workflow
        state = self.root/name
        cfg = self.root/(name+'.config.json')
        cfg.write_text('{"draft_backend":"wechat_api_mock","upload_enabled":true,"body_min_chars":20}')
        article = fixture(self.root)
        work = Workflow(state, config(draft_backend='wechat_api_mock', upload_enabled=True), clock=lambda: NOW)
        try:
            work.prepare(article, self.root, self.root/(name+'.preview'))
            work.approve(article['id'], '独立审核者', {k: True for k in CHECKLIST})
            self.assertEqual(work.upload(article['id'], confirmed=True)['state'], 'draft_uploaded')
        finally:
            work.close()
        return state, cfg, state.with_name(state.name+'.wechat-api.sqlite3'), state.with_name(state.name+'.wechat-api-server.sqlite3')

    def test_api_mock_history_uses_its_journal_and_server_without_mutation(self):
        state, cfg, journal, server = self.api_history()
        before = {p: (p.read_bytes(), p.stat().st_mode) for p in (state, journal, server)}
        entries = set(self.root.rglob('*'))
        with patch('wechat_studio.wechat_api.WechatAPIAdapter', side_effect=AssertionError('no construction')):
            with patch('socket.socket', side_effect=AssertionError('network forbidden')):
                result = inspect_readiness(cfg, state)
        self.assertTrue(result['local_ready'], result)
        checks = {c['code']: c for c in result['checks']}
        self.assertEqual(checks['wechat_api_mock_history']['status'], 'pass')
        self.assertNotIn('mock_remote_history', checks)
        self.assertEqual(entries, set(self.root.rglob('*')))
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mode) for p in (state, journal, server)})
        self.assertFalse(result['wechat_draft_ready'])

    def test_readonly_doctor_rejects_changed_draft_body_despite_valid_old_receipt(self):
        from contextlib import closing
        state, cfg, journal, server = self.api_history()
        with closing(sqlite3.connect(server)) as db:
            row = db.execute('SELECT media_id,article FROM mock_api_drafts').fetchone()
            payload = json.loads(row[1])
            payload['content'] = payload['content'].replace('结构化输出', '错误消息')
            db.execute('UPDATE mock_api_drafts SET article=? WHERE media_id=?',
                       (json.dumps(payload, ensure_ascii=False), row[0]))
            db.commit()
        before = {p: p.read_bytes() for p in (state, journal, server)}
        report = inspect_readiness(cfg, state)
        self.assertFalse(report['local_ready'])
        self.assertIn('wechat_api_mock_history', report['blockers'])
        self.assertEqual(before, {p: p.read_bytes() for p in (state, journal, server)})

    def test_api_missing_journal_or_server_is_not_recreated(self):
        for missing in ('journal', 'server'):
            state, cfg, journal, server = self.api_history(missing+'.sqlite3')
            target = journal if missing == 'journal' else server
            target.unlink()
            result = inspect_readiness(cfg, state)
            self.assertFalse(result['local_ready'])
            self.assertIn('wechat_api_mock_history', result['blockers'])
            self.assertFalse(target.exists())

    def test_api_history_rejects_identity_mismatch_empty_history_and_pending_wal(self):
        for scenario in ('identity', 'server-history', 'operation-history', 'wal'):
            state, cfg, journal, server = self.api_history(scenario+'.sqlite3')
            if scenario == 'identity':
                with contextlib.closing(sqlite3.connect(server)) as db:
                    with db:
                        db.execute("UPDATE mock_api_meta SET value=? WHERE key='identity'", ('0'*32,))
            elif scenario == 'server-history':
                with contextlib.closing(sqlite3.connect(server)) as db:
                    with db:
                        db.execute('DELETE FROM mock_api_media')
                        db.execute('DELETE FROM mock_api_drafts')
            elif scenario == 'operation-history':
                with contextlib.closing(sqlite3.connect(journal)) as db:
                    with db:
                        db.execute('DELETE FROM wc_api_operations')
            else:
                Path(str(journal)+'-wal').write_bytes(b'pending nonempty WAL fixture')
            before = {p: p.read_bytes() for p in (state, journal, server)}
            result = inspect_readiness(cfg, state)
            self.assertFalse(result['local_ready'], scenario)
            self.assertIn('wechat_api_mock_history', result['blockers'])
            self.assertEqual(before, {p: p.read_bytes() for p in (state, journal, server)})

    def test_backend_binding_mismatch_is_closed_even_without_operations(self):
        from wechat_studio.store import Store
        for configured, recorded in (('mock', 'wechat_api_mock'), ('wechat_api_mock', 'mock')):
            state = self.root/(configured+'.sqlite3')
            cfg = self.root/(configured+'.json')
            cfg.write_text(json.dumps({'draft_backend': configured}))
            store = Store(state)
            store.db.execute("INSERT INTO wc_meta VALUES('draft_backend',?)", (recorded,))
            store.close()
            result = inspect_readiness(cfg, state)
            self.assertFalse(result['local_ready'])
            self.assertIn('draft_backend_binding', result['blockers'])

    def test_fresh_api_configuration_does_not_create_delivery_history(self):
        cfg = self.root/'api-config.json'
        cfg.write_text('{"draft_backend":"wechat_api_mock"}')
        state = self.root/'new/state.sqlite3'
        before = set(self.root.rglob('*'))
        result = inspect_readiness(cfg, state)
        self.assertTrue(result['local_ready'])
        self.assertEqual(before, set(self.root.rglob('*')))

    def test_mock_upload_flag_does_not_establish_real_account_permissions(self):
        config = self.root/'config.json'
        config.write_text('{"upload_enabled":true}')
        result = inspect_readiness(config, self.root/'state.sqlite3', target='wechat-draft')
        self.assertFalse(result['ready'])
        self.assertFalse(result['wechat_draft_ready'])
        self.assertIn('live_wechat_adapter', result['blockers'])
        self.assertIn('account_permissions', result['blockers'])
        self.assertIn('real_reconciliation', result['blockers'])

    def test_unavailable_live_config_is_explained_without_touching_state(self):
        config = self.root/'config.json'
        config.write_text('{"mode":"live"}')
        result = inspect_readiness(config, self.root/'state.sqlite3')
        self.assertFalse(result['ready'])
        self.assertIn('config', result['blockers'])
        self.assertFalse((self.root/'state.sqlite3').exists())

    def test_unknown_database_is_readonly_and_blocks_local_use(self):
        path = self.root/'state.sqlite3'
        with contextlib.closing(sqlite3.connect(path)) as db:
            with db:
                db.execute('CREATE TABLE wc_meta(key TEXT PRIMARY KEY,value TEXT)')
                db.execute("INSERT INTO wc_meta VALUES('schema','2')")
        before = path.read_bytes()
        mode = path.stat().st_mode
        result = inspect_readiness(state=path)
        self.assertFalse(result['local_ready'])
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(mode, path.stat().st_mode)
        self.assertFalse(Path(str(path)+'-wal').exists())

    def test_doctor_exit_status_and_no_workflow_initialization(self):
        output = io.StringIO()
        with patch('wechat_studio.cli.Workflow', side_effect=AssertionError('state opened')):
            with contextlib.redirect_stdout(output):
                code = main(['--state', str(self.root/'state.sqlite3'), 'doctor',
                             '--target', 'automated'])
        self.assertEqual(code, 3)
        result = json.loads(output.getvalue())
        self.assertIn('automatic_composition', result['blockers'])
        self.assertIn('scheduled_worker', result['blockers'])

    def test_prepare_quality_failure_has_nonzero_exit(self):
        article = fixture(self.root)
        article['claims'] = []
        source = self.root/'article.json'
        source.write_text(json.dumps(article, ensure_ascii=False))
        cfg = self.root/'cfg.json'
        cfg.write_text('{"body_min_chars":20}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(['--config', str(cfg), '--state', str(self.root/'state.sqlite3'),
                         'prepare', '--input', str(source), '--output', str(self.root/'preview')])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out.getvalue())['state'], 'review_failed')

    def test_upload_failure_unknown_expired_are_not_reported_as_shell_success(self):
        for state in ('upload_failed', 'upload_unknown', 'token_expired'):
            with self.subTest(state=state):
                worker = MagicMock()
                worker.upload.return_value = {'id':'one', 'state':state, 'receipt':None,
                                              'reason':'test_scenario'}
                with patch('wechat_studio.cli.Workflow', return_value=worker):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main(['upload','one','--confirm-upload']), 3)
                worker.close.assert_called_once()

    def test_unconfirmed_reconciliation_is_not_shell_success(self):
        worker = MagicMock()
        worker.reconcile.return_value = {'id':'one', 'confirmed':False, 'unresolved':0,
                                         'operations':[], 'delivery_writes':0}
        with patch('wechat_studio.cli.Workflow', return_value=worker):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(['reconcile','one']), 3)
        worker.close.assert_called_once()

    def test_missing_remote_history_blocks_readiness_without_recreating_it(self):
        from wechat_studio.store import Store
        state = self.root/'state.sqlite3'
        store = Store(state)
        try:
            store.db.execute("INSERT INTO wc_operations(id,article_id,kind,payload_hash,state,"
                             "updated_at) VALUES('op','one','create_draft','hash','unknown','now')")
        finally:
            store.close()
        result = inspect_readiness(state=state)
        self.assertFalse(result['local_ready'])
        self.assertIn('mock_remote_history', result['blockers'])
        self.assertFalse(state.with_name(state.name+'.mock.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()
