"""Fail-closed Access JWT validation. Never trust the email proxy header alone."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import jwt


class AdminError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class Settings:
    origin: str
    team: str
    audience: str
    email: str
    directory: Path
    allow_live: bool = False
    daily_limit: int = 3

    def __post_init__(self):
        p = urlsplit(self.origin)
        if (p.scheme != 'https' or not p.hostname or p.netloc != p.hostname
                or p.path or p.query or p.fragment
                or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,63}', p.hostname)):
            raise ValueError('STUDIO_PUBLIC_ORIGIN 必须是无路径、无端口的 HTTPS 域名。')
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', self.team):
            raise ValueError('STUDIO_CF_TEAM 必须是 Cloudflare 团队名称，不是 URL。')
        if not re.fullmatch(r'[a-fA-F0-9]{64}', self.audience):
            raise ValueError('STUDIO_CF_AUD 必须填写应用的 64 位 AUD。')
        if (self.email != self.email.lower() or len(self.email) > 254
                or not re.fullmatch(r'[^\s@*,<>]+@[^\s@*,<>]+\.[^\s@*,<>]+', self.email)):
            raise ValueError('STUDIO_ADMIN_EMAIL 必须指定一个小写邮箱，不接受通配符。')
        if type(self.allow_live) is not bool or type(self.daily_limit) is not int or not 1 <= self.daily_limit <= 100:
            raise ValueError('真实调用开关或每日次数上限无效。')

    @property
    def issuer(self):
        return f'https://{self.team}.cloudflareaccess.com'

    @classmethod
    def environment(cls):
        needed = ('STUDIO_PUBLIC_ORIGIN', 'STUDIO_CF_TEAM', 'STUDIO_CF_AUD',
                  'STUDIO_ADMIN_EMAIL', 'STUDIO_STATE_DIR')
        if any(not os.environ.get(k) for k in needed):
            raise ValueError('缺少配置：请填写 deploy/admin.env.example 的全部必填项。')
        switch = os.environ.get('STUDIO_ALLOW_LIVE', '0')
        if switch not in ('0', '1'):
            raise ValueError('STUDIO_ALLOW_LIVE 只能是 0 或 1。')
        raw_limit = os.environ.get('STUDIO_DAILY_REQUEST_LIMIT', '3')
        try:
            daily_limit = int(raw_limit)
        except ValueError:
            raise ValueError('STUDIO_DAILY_REQUEST_LIMIT 必须是整数。') from None
        return cls(*(os.environ[k] for k in needed[:4]),
                   Path(os.environ[needed[4]]), switch == '1', daily_limit)


class AccessAuth:
    def __init__(self, settings: Settings, master: bytes):
        self.settings, self.master = settings, master
        # A fixed trusted issuer; attacker-controlled jku/x5u headers are never used.
        self.jwks = jwt.PyJWKClient(settings.issuer + '/cdn-cgi/access/certs',
                                   cache_keys=False, cache_jwk_set=True, lifespan=300, timeout=5)

    def verify(self, token: str) -> dict:
        if not token or len(token) > 16384:
            raise AdminError(401, '请先通过 Cloudflare Access 登录。')
        try:
            header = jwt.get_unverified_header(token)
            if (header.get('alg') != 'RS256' or not isinstance(header.get('kid'), str)
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', header['kid'])):
                raise ValueError('invalid header')
            key = self.jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=['RS256'],
                                audience=self.settings.audience, issuer=self.settings.issuer,
                                options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'email']})
            if (type(claims['exp']) is not int or type(claims['iat']) is not int
                    or not isinstance(claims['sub'], str) or not 1 <= len(claims['sub']) <= 256
                    or not isinstance(claims['email'], str)
                    or claims['email'].lower() != self.settings.email):
                raise ValueError('identity not permitted')
        except Exception:
            # No token, claims, JWKS URL or provider exception text in errors/logs.
            raise AdminError(401, '登录失效或账号不在管理员名单，请重新登录。') from None
        return {'email': self.settings.email, 'subject': claims['sub'],
                'csrf': self.digest('csrf', token)}

    def digest(self, purpose: str, value: str) -> str:
        return hmac.new(self.master, (purpose + '\0' + value).encode(), hashlib.sha256).hexdigest()
