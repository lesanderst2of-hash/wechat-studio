"""Real RSA verification + ASGI routes + private SQLite. No provider/cloud traffic."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from starlette.testclient import TestClient

from wechat_studio.admin.auth import AdminError, Settings
from wechat_studio.admin.server import AdminApplication
from wechat_studio.admin.store import Store, initialize
from wechat_studio.justone_sources.justone import HttpResponse

TOKEN = 'synthetic-test-only-JustOne-Secret-123'
OPTS = {'keyword': '人工智能', 'sources': ['zhihu'], 'sort': 'latest', 'period': 'week'}


class AdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'private'
        initialize(self.directory)
        self.settings = Settings('https://studio.example.test', 'test-team', 'a'*64,
                                 'owner@example.test', self.directory, True, 3)
        self.app = AdminApplication(self.settings)
        self.mock_keys(self.app)
        self.token = self.signed()
        self.csrf = self.app.auth.verify(self.token)['csrf']
        self.client = TestClient(self.app, base_url=self.settings.origin)
        self.addCleanup(self.client.close)
        self.calls = []
        guard = patch('socket.getaddrinfo', side_effect=AssertionError('external DNS forbidden'))
        guard.start()
        self.addCleanup(guard.stop)
        guard = patch('socket.socket.connect', side_effect=AssertionError('external network forbidden'))
        guard.start()
        self.addCleanup(guard.stop)
        adapter = patch('wechat_studio.justone_sources.justone._http', self.provider)
        adapter.start()
        self.addCleanup(adapter.stop)

    def mock_keys(self, app):
        app.auth.jwks.get_signing_key_from_jwt = lambda t: SimpleNamespace(key=self.private.public_key())

    def signed(self, **changes):
        now = int(time.time())
        claims = {'iss': self.settings.issuer, 'aud': [self.settings.audience], 'sub': 'synthetic-owner',
                  'email': self.settings.email, 'iat': now-2, 'exp': now+3600}
        claims.update(changes)
        return jwt.encode(claims, self.private, algorithm='RS256', headers={'kid': 'synthetic-test-key'})

    def headers(self, **changes):
        h = {'Cf-Access-Jwt-Assertion': self.token, 'X-Control-Key': self.csrf,
             'Origin': self.settings.origin, 'Sec-Fetch-Site': 'same-origin'}
        h.update(changes)
        return h

    def post(self, path, data, **kwargs):
        return self.client.post(path, json=data, headers=self.headers(**kwargs))

    def provider(self, request, timeout):
        self.calls.append(request)
        return HttpResponse(200, json.dumps({'code': 0, 'data': {'items': [
            {'id': 'one', 'title': '合成标题', 'excerpt': TOKEN,
             'url': 'https://www.zhihu.com/question/123', 'author': {'name': '测试作者'}}]}}).encode())

    def save(self):
        self.assertEqual(self.post('/api/credential', {'action': 'save', 'token': TOKEN}).status_code, 200)

    def search(self, rid='test-request-0001', **changes):
        return self.post('/api/search', {**OPTS, 'request_id': rid, 'confirm_billable': True, **changes})

    def test_missing_login_protects_all_routes(self):
        for path in ('/', '/app.js', '/app.css', '/api/status', '/unknown'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.post('/api/credential', json={'action':'delete'},
                                         headers={'Origin': self.settings.origin}).status_code, 401)
        self.assertEqual(self.calls, [])

    def test_forged_email_header_is_not_identity(self):
        self.assertEqual(self.client.get('/', headers={'Cf-Access-Authenticated-User-Email': self.settings.email}).status_code, 401)

    def test_real_rsa_signed_token_admits_owner(self):
        result = self.client.get('/', headers=self.headers())
        self.assertEqual(result.status_code, 200)
        self.assertIn(self.csrf, result.text)
        self.assertNotIn(self.token, result.text)

    def test_expired_wrong_audience_issuer_email_or_subject_rejected(self):
        for override in ({'exp': 1}, {'aud': 'wrong'}, {'iss': 'https://evil.test'},
                         {'email': 'other@example.test'}, {'sub': ''}, {'iat': int(time.time())+1000},
                         {'exp': True}, {'email': None}):
            with self.subTest(override=override):
                r = self.client.get('/', headers={'Cf-Access-Jwt-Assertion': self.signed(**override)})
                self.assertEqual(r.status_code, 401)

    def test_missing_required_claim(self):
        decoded = jwt.decode(self.token, options={'verify_signature': False})
        for name in ('iss', 'aud', 'exp', 'iat', 'sub', 'email'):
            claims = dict(decoded)
            claims.pop(name)
            bad = jwt.encode(claims, self.private, algorithm='RS256', headers={'kid':'synthetic-test-key'})
            self.assertEqual(self.client.get('/', headers={'Cf-Access-Jwt-Assertion':bad}).status_code,401)

    def test_wrong_signature_and_algorithm(self):
        wrong = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        claims = jwt.decode(self.token, options={'verify_signature': False})
        for bad in (jwt.encode(claims, wrong, algorithm='RS256', headers={'kid':'synthetic-test-key'}),
                    jwt.encode(claims, 'x'*64, algorithm='HS256', headers={'kid':'synthetic-test-key'})):
            self.assertEqual(self.client.get('/', headers={'Cf-Access-Jwt-Assertion':bad}).status_code,401)

    def test_jwks_failure_fails_closed_without_exception_text(self):
        with patch.object(self.app.auth.jwks, 'get_signing_key_from_jwt', side_effect=ValueError(TOKEN)):
            r = self.client.get('/', headers=self.headers())
        self.assertEqual(r.status_code,401)
        self.assertNotIn(TOKEN,r.text)

    def test_bad_host_and_proxy_spoof(self):
        r = self.client.get('/', headers=self.headers(Host='evil.test', **{'X-Forwarded-Host':'studio.example.test'}))
        self.assertEqual(r.status_code,403)

    def test_cross_origin_or_csrf_rejected(self):
        for h in ({'Origin':'https://evil.test'}, {'X-Control-Key':'wrong'}, {'Sec-Fetch-Site':'cross-site'}):
            self.assertEqual(self.post('/api/plan', OPTS, **h).status_code,403)

    def test_api_get_requires_csrf(self):
        self.assertEqual(self.client.get('/api/status',headers={'Cf-Access-Jwt-Assertion':self.token}).status_code,403)

    def test_duplicate_sensitive_headers(self):
        h = list(self.headers().items()) + [('Origin', self.settings.origin)]
        self.assertEqual(self.client.post('/api/plan',json=OPTS,headers=h).status_code,400)

    def test_security_headers(self):
        r = self.client.get('/',headers=self.headers())
        for k,v in {'Cache-Control':'no-store','X-Frame-Options':'DENY','Referrer-Policy':'no-referrer'}.items():
            self.assertEqual(r.headers[k],v)
        self.assertIn("script-src 'self'",r.headers['Content-Security-Policy'])
        self.assertNotIn('access-control-allow-origin',r.headers)

    def test_preview_does_not_call_provider(self):
        r = self.post('/api/plan',OPTS)
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()['requests_sent'],0)
        self.assertEqual(self.calls,[])

    def test_default_real_call_switch_is_closed(self):
        app = AdminApplication(Settings(self.settings.origin,self.settings.team,self.settings.audience,
                                       self.settings.email,self.directory))
        identity = self.app.auth.verify(self.token)
        with self.assertRaises(AdminError) as caught:
            app.search({**OPTS,'request_id':'test-request-0001','confirm_billable':True},identity)
        self.assertEqual(caught.exception.status,403)
        self.assertEqual(self.calls,[])

    def test_credential_encrypted_not_echoed_and_survives_restart(self):
        self.save()
        self.assertEqual(self.calls,[])
        self.assertNotIn(TOKEN.encode(),(self.directory/'admin.sqlite3').read_bytes())
        reopened = Store(self.directory)
        self.assertEqual(reopened.setting('justone'),TOKEN)
        r = self.client.get('/api/status',headers=self.headers())
        self.assertTrue(r.json()['credential_configured'])
        self.assertNotIn(TOKEN,r.text)

    def test_credential_delete_preserves_history(self):
        self.save()
        self.search()
        self.assertEqual(self.post('/api/credential',{'action':'delete'}).status_code,200)
        state = self.app.store.snapshot(3)
        self.assertEqual(state['reserved'],1)
        self.assertEqual(len(state['history']),1)
        self.assertEqual(self.search('test-request-0002').status_code,400)

    def test_missing_or_invalid_credential(self):
        self.assertEqual(self.search().status_code,400)
        for token in ('replace_me',' bad token ',4,''):
            self.assertEqual(self.post('/api/credential',{'action':'save','token':token}).status_code,400)
        self.assertEqual(self.calls,[])

    def test_real_adapter_synthetic_response_and_duplicate(self):
        self.save()
        r = self.search()
        self.assertEqual(r.status_code,200)
        self.assertTrue(r.json()['ok'])
        self.assertNotIn(TOKEN,r.text)
        self.assertFalse(r.json()['items'][0]['verified'])
        self.assertEqual(self.search().json(),r.json())
        self.assertEqual(len(self.calls),1)

    def test_restarted_app_reuses_result_and_reservations(self):
        self.save()
        first=self.search().json()
        app = AdminApplication(self.settings)
        identity = self.app.auth.verify(self.token)
        result = app.search({**OPTS,'request_id':'test-request-0001','confirm_billable':True},identity)
        self.assertEqual(first,result)
        self.assertEqual(app.store.snapshot(3)['reserved'],1)
        self.assertEqual(len(self.calls),1)

    def test_same_id_different_query_rejected(self):
        self.save()
        self.search()
        self.assertEqual(self.search(keyword='different').status_code,409)
        self.assertEqual(len(self.calls),1)

    def test_credential_rotation_does_not_conflict_completed_request(self):
        self.save()
        first=self.search()
        self.assertEqual(first.status_code,200)
        rotated = self.post('/api/credential',{'action':'save','token':TOKEN + '-rotated'})
        self.assertEqual(rotated.status_code,200)
        retry = self.search()
        self.assertEqual(retry.status_code,200)
        self.assertEqual(retry.json(),first.json())
        self.assertEqual(len(self.calls),1)

    def test_store_connections_use_wal_and_busy_timeout(self):
        with self.app.store.db() as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0],'wal')
            self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0],5000)

    def test_daily_limit_environment_must_be_an_integer(self):
        env = {'STUDIO_PUBLIC_ORIGIN':'https://studio.example.test','STUDIO_CF_TEAM':'test-team',
               'STUDIO_CF_AUD':'a'*64,'STUDIO_ADMIN_EMAIL':'owner@example.test',
               'STUDIO_STATE_DIR':str(self.directory),'STUDIO_DAILY_REQUEST_LIMIT':'three'}
        with patch.dict(os.environ,env,clear=True):
            with self.assertRaises(ValueError) as caught:
                Settings.environment()
        self.assertIn('STUDIO_DAILY_REQUEST_LIMIT',str(caught.exception))

    def test_budget_checked_for_whole_batch(self):
        self.save()
        self.search()
        self.assertEqual(self.search('test-request-0002',sources=['wechat','zhihu','xiaohongshu']).status_code,429)
        self.assertEqual(len(self.calls),1)

    def test_no_confirmation_no_calls(self):
        self.save()
        self.assertEqual(self.search(confirm_billable=False).status_code,400)
        self.assertEqual(self.app.store.snapshot(3)['reserved'],0)

    def test_unknown_keeps_budget_and_blocks_until_acknowledged(self):
        self.save()
        with patch('wechat_studio.justone_sources.justone._http',side_effect=TimeoutError(TOKEN)):
            r=self.search()
        self.assertFalse(r.json()['ok'])
        self.assertNotIn(TOKEN,r.text)
        self.assertEqual(self.app.store.snapshot(3)['unresolved'],1)
        self.assertEqual(self.search('test-request-0002').status_code,409)
        self.assertEqual(self.post('/api/acknowledge',{'request_id':'test-request-0001','confirmed':True}).status_code,200)
        self.assertEqual(self.app.store.snapshot(3)['reserved'],1)
        self.assertEqual(self.search().status_code,409)
        self.assertEqual(self.search('test-request-0002').status_code,200)

    def test_partial_failure_keeps_successful_results(self):
        self.save()
        def response(req,timeout):
            if '/zhihu/' in req.full_url:
                raise TimeoutError()
            return self.provider(req,timeout)
        with patch('wechat_studio.justone_sources.justone._http',response):
            r=self.search(sources=['wechat','zhihu','xiaohongshu'])
        self.assertEqual(len(r.json()['items']),2)
        self.assertEqual(self.app.store.snapshot(3)['reserved'],3)

    def test_inflight_lock_prevents_acknowledgement_and_other_batches(self):
        self.save()
        started=threading.Event()
        finish=threading.Event()
        def slow(req,timeout):
            started.set()
            finish.wait(5)
            return self.provider(req,timeout)
        identity=self.app.auth.verify(self.token)
        opts={**OPTS,'request_id':'test-request-0001','confirm_billable':True}
        with patch('wechat_studio.justone_sources.justone._http',slow):
            thread=threading.Thread(target=lambda:self.app.search(opts,identity))
            thread.start()
            self.assertTrue(started.wait(3))
            try:
                with self.assertRaises(AdminError):
                    self.app.store.acknowledge('test-request-0001')
                other=AdminApplication(self.settings)
                with self.assertRaises(AdminError):
                    other.search({**opts,'request_id':'test-request-0002'},identity)
            finally:
                finish.set()
                thread.join(5)
        self.assertEqual(len(self.calls),1)

    def test_crashed_reservation_remains_after_reopen(self):
        self.app.store.reserve('test-request-crash','sig',2,3)
        reopened=Store(self.directory)
        self.assertEqual(reopened.snapshot(3)['unresolved'],1)
        reopened.acknowledge('test-request-crash')
        self.assertEqual(reopened.snapshot(3)['reserved'],2)
        with self.assertRaises(AdminError):
            reopened.reserve('test-request-crash','sig',2,3)

    def test_wrong_master_key_refused(self):
        (self.directory/'master.key').write_bytes(Fernet.generate_key())
        with self.assertRaises(Exception):
            Store(self.directory)

    def test_missing_database_not_recreated(self):
        (self.directory/'admin.sqlite3').unlink()
        with self.assertRaises(Exception):
            Store(self.directory)
        self.assertFalse((self.directory/'admin.sqlite3').exists())

    def test_no_state_reinitialization_or_symlink(self):
        with self.assertRaises(ValueError):
            initialize(self.directory)
        link=Path(self.temp.name)/'link'
        link.symlink_to(self.directory,target_is_directory=True)
        with self.assertRaises(ValueError):
            Store(link)

    def test_private_permissions_enforced(self):
        self.assertEqual((self.directory/'master.key').stat().st_mode&0o777,0o600)
        (self.directory/'master.key').chmod(0o644)
        with self.assertRaises(ValueError):
            Store(self.directory)

    def test_owner_change_refused(self):
        with self.assertRaises(ValueError):
            AdminApplication(Settings(self.settings.origin,self.settings.team,self.settings.audience,
                                      'different@example.test',self.directory))

    def test_wechat_registration_does_not_connect_or_accept_secret(self):
        data={'name':'我的号','appid':'wx'+'a'*16}
        self.assertEqual(self.post('/api/wechat',data).status_code,200)
        self.assertEqual(self.post('/api/wechat',{**data,'appsecret':'no'}).status_code,400)
        result=self.client.get('/api/status',headers=self.headers()).json()
        self.assertFalse(result['wechat_connected'])
        self.assertFalse(result['publishing_enabled'])
        self.assertEqual(result['wechat']['status'],'registered_not_connected')
        self.assertEqual(self.calls,[])

    def test_bad_json_duplicates_type_and_size(self):
        for body,content_type,expected in [('[]','application/json',400),
                ('{"keyword":"a","keyword":"b"}','application/json',400),
                ('{oops','application/json',400),('x','text/plain',415),
                ('"'+'x'*17000+'"','application/json',413)]:
            r=self.client.post('/api/plan',content=body,headers=self.headers(**{'Content-Type':content_type}))
            self.assertEqual(r.status_code,expected)
        self.assertEqual(self.calls,[])

    def test_no_query_credentials_or_arbitrary_endpoints(self):
        self.assertEqual(self.client.get('/?token=bad',headers=self.headers()).status_code,400)
        self.assertEqual(self.post('/api/publish',{}).status_code,404)
        self.assertEqual(self.post('/api/search',{**OPTS,'url':'https://evil.test'}).status_code,400)

    def test_history_result_is_authenticated_and_does_not_repeat_call(self):
        self.save()
        self.search()
        r=self.post('/api/result',{'request_id':'test-request-0001'})
        self.assertEqual(r.status_code,200)
        self.assertNotIn(TOKEN,r.text)
        self.assertEqual(len(self.calls),1)

    def test_ui_has_no_browser_storage_or_html_injection(self):
        r=self.client.get('/app.js',headers=self.headers())
        for forbidden in ('innerHTML','localStorage','sessionStorage','document.cookie','eval('):
            self.assertNotIn(forbidden,r.text)
        self.assertIn('textContent',r.text)
        self.assertIn('credentials:"same-origin"',r.text)

    def test_invalid_deployment_settings(self):
        cases=[{'origin':'http://studio.example.test'}, {'origin':'https://studio.example.test/path'},
               {'origin':'https://user@studio.example.test'}, {'team':'evil.test/path'},
               {'email':'*'}, {'audience':''}, {'daily_limit':True}, {'daily_limit':0}]
        initial=dict(origin=self.settings.origin,team=self.settings.team,audience=self.settings.audience,
                     email=self.settings.email,directory=self.directory)
        for overrides in cases:
            with self.subTest(overrides=overrides),self.assertRaises(ValueError):
                Settings(**(initial|overrides))


if __name__=='__main__':
    unittest.main()
