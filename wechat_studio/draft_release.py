"""Publish one already-uploaded draft. This is not a mass send.

WeChat's current publish call is ``POST /cgi-bin/freepublish/submit`` with the
draft ``media_id``. Followers are not pushed a broadcast: ``/cgi-bin/message/mass/sendall``
is not implemented and is rejected by both this transport and the draft transport.

The draft HTTPS allowlist is unchanged. This module owns the single publish
route, and it is constructed only after an explicit per-invocation opt-in.
"""

import re
from urllib.parse import urlencode

from .adapter import AdapterError, CapabilityUnconfirmed, InvalidPayload, ResultUnknown
from .wechat_connection import connection_profile, require_capabilities
from .wechat_http import WechatHTTPS, _json_bytes, _text
from .wechat_live import _VerifiedProvider
from .wechat_tokens import (CredentialAccountMismatch, InvalidCredentials,
                            TokenManager, WechatCredentials, account_fingerprint)

RELEASE_PATH = "/cgi-bin/freepublish/submit"
_TOKEN = "/cgi-bin/stable_token"


class ReleaseRefused(AdapterError):
    code = "release_not_authorized"


class ReleaseRejected(AdapterError):
    code = "wechat_api_rejected"


def _media_id(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=.+:/-]{1,512}", value)
            or "://" in value):
        raise InvalidPayload()
    return value


class ReleaseHTTPS(WechatHTTPS):
    """Token plus one publish route. Draft writes and mass sends stay refused."""

    def request(self, method, path, *, query=None, json=None, body=None, headers=None):
        self.check_access()
        if path == _TOKEN:
            return super().request(method, path, query=query, json=json, body=body, headers=headers)
        if method != "POST" or path != RELEASE_PATH:
            raise InvalidPayload()
        if (not isinstance(query, dict) or set(query) != {"access_token"}
                or not _text(query.get("access_token"), 4096)
                or body is not None or headers not in (None, {})):
            raise InvalidPayload()
        if not isinstance(json, dict) or set(json) != {"media_id"}:
            raise InvalidPayload()
        _media_id(json["media_id"])
        data = _json_bytes(json)
        return self._dispatch(path, RELEASE_PATH + "?" + urlencode(query), data,
                              "application/json; charset=utf-8")


class ReleaseClient:
    """One publish submission. A token error does not send the body again."""

    def __init__(self, transport, tokens):
        self.transport = transport
        self.tokens = tokens

    def submit_draft(self, media_id):
        media_id = _media_id(media_id)
        token = self.tokens.get_token()
        try:
            response = self.transport.request(
                "POST", RELEASE_PATH, query={"access_token": token},
                json={"media_id": media_id})
        except AdapterError:
            raise
        except Exception:
            raise ResultUnknown() from None
        if not isinstance(response, dict):
            raise ResultUnknown()
        code = response.get("errcode", 0)
        if type(code) is not int:
            raise ResultUnknown()
        if code:
            raise ResultUnknown() if code in {40001, 40014, 42001} else ReleaseRejected()
        publish_id = response.get("publish_id")
        if type(publish_id) is int and publish_id > 0:
            publish_id = str(publish_id)
        if not isinstance(publish_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", publish_id):
            raise ResultUnknown()
        return {"status": "released", "publish_id": publish_id, "simulation": False,
                "mass_send": False, "endpoint": RELEASE_PATH}


def build_release_client(profile_value, provider, *, allow_live=False, confirm=False,
                         transport_factory=None):
    """Assemble the publish client only after every gate. No socket before that."""
    if allow_live is not True or confirm is not True:
        raise ReleaseRefused()
    profile = connection_profile(profile_value, require_account=True)
    require_capabilities(profile, "stable_token")
    if not callable(provider):
        raise InvalidCredentials()
    credentials = provider()
    if not isinstance(credentials, WechatCredentials):
        raise InvalidCredentials()
    if account_fingerprint(credentials.app_id) != profile["account_fingerprint"]:
        raise CredentialAccountMismatch()
    factory = transport_factory or (lambda fingerprint: ReleaseHTTPS(fingerprint, allow_network=True))
    transport = factory(profile["account_fingerprint"])
    if type(transport) is not ReleaseHTTPS or transport.simulation is not False:
        raise ReleaseRefused()
    if transport.account_fingerprint != profile["account_fingerprint"]:
        raise CredentialAccountMismatch()
    manager = TokenManager(transport, _VerifiedProvider(provider, credentials),
                           allow_credentials=True)
    return ReleaseClient(transport, manager)
