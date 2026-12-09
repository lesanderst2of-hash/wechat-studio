"""ASGI admin: Access on every route, same-origin writes, no anonymous bypass."""
from __future__ import annotations

import asyncio
import hmac
import json
import re

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from .auth import AccessAuth, AdminError, Settings
from .store import Store
from .page import HTML, CSS, JS
from ..justone_sources.justone import JustOneClient, _redact, _unique_object, search_plan

HEADERS = {
    'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    'Strict-Transport-Security': 'max-age=31536000',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
}


def check_fields(data, fields, required=()):
    if not isinstance(data, dict) or set(data) - set(fields) or set(required) - set(data):
        raise AdminError(400, '请求字段不正确。')


def request_options(data, live=False):
    fields = {'keyword', 'sources', 'sort', 'period'}
    check_fields(data, fields | ({'request_id', 'confirm_billable'} if live else set()), fields)
    if (not isinstance(data['keyword'], str) or any(ord(c) < 32 for c in data['keyword'])
            or not isinstance(data['sources'], list) or not 1 <= len(data['sources']) <= 3
            or any(not isinstance(x, str) for x in data['sources'])
            or not isinstance(data['sort'], str) or not isinstance(data['period'], str)):
        raise AdminError(400, '请填写关键词并选择有效平台。')
    options = {k: data[k] for k in fields}
    options['sources'] = tuple(dict.fromkeys(options['sources']))
    options['keyword'] = options['keyword'].strip()
    try:
        search_plan(**options)
    except (ValueError, TypeError):
        raise AdminError(400, '检索参数无效。') from None
    return options


def request_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{16,80}', value):
        raise AdminError(400, '请求编号无效。')
    return value


class AdminApplication:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = Store(settings.directory)
        self.auth = AccessAuth(settings, self.store.master)
        self.store.bind(self.auth.digest('owner', settings.email + '\0' + settings.issuer + '\0' + settings.audience))

    def guard(self, request):
        for header in ('host', 'origin', 'cf-access-jwt-assertion', 'x-control-key',
                       'content-length', 'content-type', 'sec-fetch-site'):
            if len(request.headers.getlist(header)) > 1:
                raise AdminError(400, '拒绝重复的请求头。')
        if request.headers.get('host') != self.settings.origin.removeprefix('https://'):
            raise AdminError(403, '请求域名不匹配。')
        if request.scope.get('query_string'):
            raise AdminError(400, '此服务不接受 URL 查询参数。')
        if request.headers.get('sec-fetch-site', 'none') not in ('same-origin', 'none'):
            raise AdminError(403, '拒绝跨站请求。')
        origin = request.headers.get('origin')
        if (origin is not None or request.method == 'POST') and origin != self.settings.origin:
            raise AdminError(403, '来源校验失败。')
        identity = self.auth.verify(request.headers.get('cf-access-jwt-assertion', ''))
        if request.url.path.startswith('/api/') and not hmac.compare_digest(
                request.headers.get('x-control-key', ''), identity['csrf']):
            raise AdminError(403, '页面会话已更新，请重新加载页面；不要重复检索。')
        return identity

    def state(self, identity):
        saved = self.store.setting('justone')
        return {**self.store.snapshot(self.settings.daily_limit), 'email': identity['email'],
                'live_enabled': self.settings.allow_live,
                'credential_configured': bool(saved),
                'wechat': self.store.setting('wechat'), 'wechat_connected': False,
                'publishing_enabled': False, 'scope': 'persistent_utc_day'}

    def search(self, data, identity):
        options = request_options(data, live=True)
        rid = request_id(data.get('request_id'))
        if not self.settings.allow_live:
            raise AdminError(403, '服务端真实调用关闭。请先完成部署验收再启用。')
        if data.get('confirm_billable') is not True:
            raise AdminError(400, '每次真实调用都必须确认可能消耗额度。')
        with self.store.exclusive():
            token = self.store.setting('justone')
            if not isinstance(token, str) or not token:
                raise AdminError(400, '请先在账号设置中配置 Just One Token。')
            # The attempt signature binds the request id to the search options
            # and the caller's identity only. The saved credential is server-side
            # state, not a request parameter: including it (raw or hashed) made
            # a credential rotation turn legitimate retries of the same request
            # id into false 409 conflicts.
            signature = self.auth.digest('attempt', json.dumps(options, sort_keys=True)
                                         + '\0' + identity['subject'])
            previous = self.store.reserve(rid, signature, len(options['sources']), self.settings.daily_limit)
            if previous is not None:
                return previous
            uncertain = False
            try:
                report = JustOneClient(token, allow_billable=True,
                                       max_requests=len(options['sources'])).search(**options)
                unknown = {'network_or_timeout', 'unexpected_response_or_transport',
                           'invalid_json', 'invalid_envelope', 'response_too_large',
                           'non_json_response', 'http_error', 'unknown_business_error'}
                uncertain = any(r.get('error', {}).get('kind') in unknown for r in report.get('results', []))
                report = _redact({**report, 'request_id': rid}, token)
            except Exception:
                uncertain = True
                report = {'mode': 'live', 'ok': False, 'items': [], 'results': [],
                          'request_id': rid, 'potentially_billable': True, 'actual_cost': None,
                          'error': '供应商结果不明，预留次数不退回，请核对账单。'}
            self.store.finish(rid, report, uncertain)
            return report

    def action(self, path, data, identity):
        if path == '/api/plan':
            return {'ok': True, 'mode': 'dry_run', 'requests_sent': 0, 'items': [],
                    'requests': search_plan(**request_options(data))}
        if path == '/api/search':
            return self.search(data, identity)
        if path == '/api/credential':
            check_fields(data, {'action', 'token'}, {'action'})
            if data['action'] == 'delete' and set(data) == {'action'}:
                self.store.save_setting('justone', None)
            elif data['action'] == 'save':
                value = data.get('token')
                if (not isinstance(value, str) or not 8 <= len(value) <= 4096
                        or any(ord(c) < 33 or ord(c) > 126 for c in value)
                        or value.lower() in {'your_token', 'your_api_key', 'replace_me'}):
                    raise AdminError(400, '请输入有效 Token，不接受占位值或空白。')
                self.store.save_setting('justone', value)
            else:
                raise AdminError(400, '凭据操作无效。')
            return {'ok': True, 'notice': '配置已更新；未调用供应商，尚未验证密钥有效性。'}
        if path == '/api/wechat':
            check_fields(data, {'name', 'appid'}, {'name', 'appid'})
            if (not isinstance(data['name'], str) or not 1 <= len(data['name'].strip()) <= 80
                    or any(ord(c) < 32 for c in data['name'])
                    or not isinstance(data['appid'], str)
                    or not re.fullmatch(r'wx[a-fA-F0-9]{16}', data['appid'])):
                raise AdminError(400, '请输入公众号备注和有效 AppID；不要输入 AppSecret。')
            self.store.save_setting('wechat', {'name': data['name'].strip(), 'appid': data['appid'],
                                               'status': 'registered_not_connected'})
            return {'ok': True, 'notice': '只保存登记信息；未授权、未连接微信，不具备发布权限。'}
        if path in ('/api/result', '/api/acknowledge'):
            check_fields(data, {'request_id', 'confirmed'}, {'request_id'})
            rid = request_id(data['request_id'])
            if path == '/api/result':
                return self.store.report(rid)
            if data.get('confirmed') is not True:
                raise AdminError(400, '必须先核对供应商账单，再确认未决记录。')
            self.store.acknowledge(rid)
            return {'ok': True, 'notice': '已记录人工确认；不退回次数、不重试，不代表供应商成功。'}
        raise AdminError(404, '接口不存在。')

    async def dispatch(self, request):
        identity = await run_in_threadpool(self.guard, request)
        path = request.url.path
        if request.method == 'GET':
            if path == '/':
                return HTMLResponse(HTML.replace('__CSRF__', identity['csrf']))
            if path == '/app.css':
                return Response(CSS, media_type='text/css')
            if path == '/app.js':
                return Response(JS, media_type='text/javascript')
            if path == '/api/status':
                return JSONResponse(await run_in_threadpool(self.state, identity))
            raise AdminError(404, '页面不存在。')
        if request.method != 'POST':
            raise AdminError(405, '不支持该方法。')
        if (request.headers.get('transfer-encoding') or request.headers.get('content-encoding')
                or request.headers.get('content-type', '').split(';')[0].strip() != 'application/json'):
            raise AdminError(415, '只接受不压缩的 JSON。')
        length = request.headers.get('content-length', '')
        if not length.isdecimal() or not 1 <= int(length) <= 16384:
            raise AdminError(413, '请求体大小不符合限制。')
        body = bytearray()
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 16384:
                    raise AdminError(413, '请求体超出限制。')
        if len(body) != int(length):
            raise AdminError(400, '请求体长度不匹配。')
        try:
            data = json.loads(body, object_pairs_hook=_unique_object,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError, UnicodeError, RecursionError):
            raise AdminError(400, 'JSON 格式无效。') from None
        return JSONResponse(await run_in_threadpool(self.action, path, data, identity))

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            while True:
                message = await receive()
                if message['type'] == 'lifespan.startup':
                    await send({'type': 'lifespan.startup.complete'})
                elif message['type'] == 'lifespan.shutdown':
                    await send({'type': 'lifespan.shutdown.complete'})
                    return
        if scope['type'] != 'http':
            return
        try:
            response = await self.dispatch(Request(scope, receive))
        except AdminError as error:
            response = JSONResponse({'error': str(error)}, status_code=error.status)
        except Exception:
            response = JSONResponse({'error': '服务暂不可用。结果可能已保存，请检查状态；不要自动重试。'}, status_code=503)
        response.headers.update(HEADERS)
        await response(scope, receive, send)


def create_app():
    return AdminApplication(Settings.environment())
