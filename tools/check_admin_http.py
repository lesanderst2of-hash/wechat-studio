"""Local HTTP integration only: synthetic RSA identity and synthetic provider data.

No Cloudflare OTP, DNS change, provider account or real API token is used.
"""
from contextlib import contextmanager
import http.client
import json
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
import uvicorn

from wechat_studio.admin.auth import Settings
from wechat_studio.admin.server import AdminApplication
from wechat_studio.admin.store import initialize
from wechat_studio.justone_sources.justone import HttpResponse


@contextmanager
def service(application):
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(application, access_log=False, log_level='critical',
                            proxy_headers=False, http='h11', ws='none')
    server = uvicorn.Server(config)
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.03)
        assert server.started, 'local HTTP service did not start'
        yield port
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
        assert not thread.is_alive(), 'HTTP service did not stop'


def main():
    checks, calls = [], []
    secret = 'synthetic-local-http-token-not-real-12345'
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)/'private'
        initialize(directory)
        settings = Settings('https://studio.example.test', 'test-team', 'a'*64,
                            'owner@example.test', directory, True, 3)
        now = int(time.time())
        token = jwt.encode({'iss':settings.issuer,'aud':[settings.audience],
                            'sub':'local-http-owner','email':settings.email,
                            'iat':now-1,'exp':now+3600}, private,
                           algorithm='RS256', headers={'kid':'local-http-key'})
        def build():
            app = AdminApplication(settings)
            app.auth.jwks.get_signing_key_from_jwt = lambda _: SimpleNamespace(key=private.public_key())
            return app
        def provider(request, timeout):
            calls.append(request.method)
            return HttpResponse(200,json.dumps({'code':0,'data':{'items':[
                {'title':'本机合成测试','url':'https://www.zhihu.com/question/1',
                 'excerpt':secret}]}}).encode())
        def req(port, path, data=None, auth=True, csrf='', origin=None):
            headers={'Host':'studio.example.test'}
            if auth:
                headers['Cf-Access-Jwt-Assertion']=token
            if csrf:
                headers['X-Control-Key']=csrf
            raw=None
            if data is not None:
                raw=json.dumps(data).encode()
                headers.update({'Origin':origin or settings.origin,'Content-Type':'application/json'})
            connection=http.client.HTTPConnection('127.0.0.1',port,timeout=10)
            try:
                connection.request('POST' if data is not None else 'GET',path,raw,headers)
                reply=connection.getresponse()
                return reply.status,reply.read().decode()
            finally:
                connection.close()
        original_connect=socket.socket.connect
        def loopback_only(sock,address):
            if isinstance(address,tuple) and address[0] not in ('127.0.0.1','::1'):
                raise AssertionError('external network is forbidden in this check')
            return original_connect(sock,address)
        with patch('socket.socket.connect',loopback_only), patch(
                'wechat_studio.justone_sources.justone._http',provider):
            with service(build()) as port:
                assert req(port,'/',auth=False)[0]==401
                checks.append('anonymous denied')
                code,html=req(port,'/')
                assert code==200
                csrf=re.search('name="control-key" content="([a-f0-9]+)"',html).group(1)
                checks.append('RSA authenticated page')
                for path in ['/app.css','/app.js']:
                    assert req(port,path)[0]==200
                checks.append('protected assets')
                opts={'keyword':'测试','sources':['zhihu'],'sort':'latest','period':'week'}
                assert req(port,'/api/plan',opts,csrf=csrf)[0]==200 and not calls
                checks.append('zero provider preview')
                assert req(port,'/api/credential',{'action':'save','token':secret},csrf=csrf)[0]==200
                assert not calls
                checks.append('encrypted credential save without provider call')
                op={**opts,'request_id':'local-http-attempt-01','confirm_billable':True}
                code,body=req(port,'/api/search',op,csrf=csrf)
                assert code==200 and json.loads(body)['ok'] and secret not in body and len(calls)==1
                checks.append('actual adapter synthetic provider search')
                assert req(port,'/api/search',op,csrf=csrf)[0]==200 and len(calls)==1
                checks.append('duplicate not billed again')
                assert req(port,'/api/plan',opts,csrf=csrf,origin='https://evil.test')[0]==403
                checks.append('cross-origin denied')
            with service(build()) as port:
                _,html=req(port,'/')
                csrf=re.search('name="control-key" content="([a-f0-9]+)"',html).group(1)
                code,body=req(port,'/api/status',csrf=csrf)
                state=json.loads(body)
                assert code==200 and state['reserved']==1 and state['credential_configured']
                assert state['last_report']['request_id']==op['request_id']
                checks.append('new service instance recovers credential budget and result')
                assert req(port,'/api/search',op,csrf=csrf)[0]==200 and len(calls)==1
                checks.append('restart replay is cached')
                assert req(port,'/api/status',auth=False,csrf=csrf)[0]==401
                checks.append('status remains authenticated')
                assert secret.encode() not in (directory/'admin.sqlite3').read_bytes()
                checks.append('no plaintext API token in database')
    print(json.dumps({'checks_passed':len(checks),'checks':checks,'synthetic_provider_requests':len(calls),
                      'real_provider_requests':0,'real_cloudflare_login':False,
                      'note':'Real loopback HTTP; authentication keys and upstream responses are synthetic.'},ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
