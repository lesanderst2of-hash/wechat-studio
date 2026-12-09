"""Draft-only API with an offline default and a separately gated HTTPS layer.

The wire contract implemented below was verified against the official
documentation on 2026-10-25; see docs/wechat-contract-verification.md for the
per-endpoint record. The one long-open observation is settled: ``show_cover_pic``
is not preserved by WeChat for this account (sent 1, read back 0; live-verified
2026-10-26), and by operator decision it is send-only — readback reports it as
drift, never as a mismatch (see readback.py).
Current official pages:
https://developers.weixin.qq.com/doc/service/api/base/api_getstableaccesstoken.html
https://developers.weixin.qq.com/doc/service/api/material/permanent/api_addmaterial.html
https://developers.weixin.qq.com/doc/service/api/material/permanent/api_uploadimage.html
https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html
https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html
https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_getdraft.html
https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_batchget.html

A verified contract is not an account permission: eligibility, quotas and
draft permission remain operator confirmations. MockWechatHTTP remains the
default CLI backend; the only real-call CLI path is ``wechat-live``, which assembles
this HTTPS stack exclusively through wechat_live.build_live_adapter after every
connection-profile gate passes. Programmatic HTTPS requires an account-bound
connection declaration, an explicitly injected token manager and independent
network/credential gates.
There is no publish/send endpoint. No token or credential is stored in this journal.

The remote fake deliberately has NO operation-id API or server idempotency key.
Create reconciliation uses two complete stable list+get scans, a pre-write snapshot,
the same simulated server identity, and exactly one matching NEW draft. Zero/multiple
matches, incomplete scans or missing journals stay unknown; they never authorize a
retry. This exercise does not prove that a real account with concurrent writers can
offer the same consistency guarantees. Unknown media uploads remain unresolved.
"""

import copy
import hashlib
import json as jsonlib
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol
from urllib.parse import urlsplit

from .adapter import (AdapterError, CapabilityUnconfirmed, DraftNotFound, IPNotWhitelisted,
                      IdempotencyConflict, InvalidPayload, ResultUnknown, TokenExpired,
                      UploadFailure, _CleanHTML, _identifier, _validated)
from .editorial import _validate_png, validate_assets
from .readback import VERSION as READBACK_VERSION, compare_draft
from .safety import WorkflowError, canonical, fingerprint, https_url, now_iso, reject_symlink_path, screen_secrets
from .wechat_connection import PATH_CAPABILITY, VERSION as CONNECTION_VERSION, connection_profile, require_capabilities


SIMULATED_TOKEN = "SIMULATION_ONLY_NOT_A_CREDENTIAL"
_ADD = "/cgi-bin/draft/add"
_UPDATE = "/cgi-bin/draft/update"
_GET = "/cgi-bin/draft/get"
_LIST = "/cgi-bin/draft/batchget"
_COVER = "/cgi-bin/material/add_material"
_INLINE = "/cgi-bin/media/uploadimg"
_TOKEN = "/cgi-bin/stable_token"
_ENDPOINTS = frozenset({_ADD, _UPDATE, _GET, _LIST, _COVER, _INLINE, _TOKEN})
_FIELDS = frozenset({"title", "digest", "content", "author", "thumb_media_id", "show_cover_pic",
                     "need_open_comment", "only_fans_can_comment", "content_source_url"})
_SNAPSHOT_PREFIX = READBACK_VERSION + ":"
MEDIA_BINDING_VERSION = "wechat-asset-metadata-v1"


class WechatAPIRejected(AdapterError):
    code = "wechat_api_rejected"


class WechatRetryLimit(AdapterError):
    code = "wechat_write_attempt_limit"


class WechatQueryLimit(AdapterError):
    code = "wechat_query_limit"


class WechatNotDispatched(AdapterError):
    code = "wechat_request_not_dispatched"


class WechatUpdateConflict(AdapterError):
    code = "wechat_update_baseline_changed"


class WechatTargetBusy(AdapterError):
    code = "wechat_target_update_unresolved"


class SimulatedTransport(Protocol):
    simulation: bool
    server_identity: str

    def request(self, method, path, *, query=None, json=None, body=None, headers=None) -> dict: ...


class _State:
    def __init__(self, path, schema, *, namespace):
        try:
            self.path = reject_symlink_path(path)
        except WorkflowError:
            raise InvalidPayload() from None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect(create=True) as db:
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            if any(not name.startswith((namespace, "sqlite_")) for name in names):
                raise InvalidPayload()
            db.executescript(schema)
        self.path.chmod(0o600)

    @contextmanager
    def connect(self, *, create=False):
        try:
            reject_symlink_path(self.path)
        except WorkflowError:
            raise InvalidPayload() from None
        if not create and not self.path.is_file():
            raise CapabilityUnconfirmed()
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()


def _media_url(value, *, wire_mode=False):
    if wire_mode:
        # WeChat hands out material URLs over plain http (observed live
        # 2026-10-26 on material/add_material: the response url was
        # "http://mmbiz.qpic.cn/..."). Requiring https rejected every
        # real cover upload as ResultUnknown after the server had already
        # accepted the file. Accept both schemes, but only for the two
        # WeChat media hosts and with the same hygiene as https_url.
        if not isinstance(value, str) or re.search(r"[\x00-\x20\x7f\\]", value):
            return False
        try:
            parts = urlsplit(value)
            return (parts.scheme in ("http", "https") and not parts.username
                    and not parts.password and not parts.fragment
                    and parts.hostname in {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"})
        except (TypeError, ValueError):
            return False
    return isinstance(value, str) and re.fullmatch(
        r"https://mmbiz\.qpic\.cn/mock/[a-f0-9]{32}/0", value) is not None


def _opaque_id(value):
    """Bound opaque API identifiers, preserving their bytes rather than inventing IDs."""
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=.+:/-]{1,512}", value)
            or "://" in value):
        raise InvalidPayload()
    return value


def _screen_response(value):
    """Non-token API responses cannot echo credentials into public return objects."""
    try:
        if len(canonical(value).encode()) > 500_000:
            raise ResultUnknown()
        screen_secrets(value)
        pending = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            if depth > 16:
                raise ResultUnknown()
            if isinstance(item, dict):
                if any(re.sub(r"[_-]", "", str(key)).lower() in {
                        "token", "accesstoken", "refreshtoken", "secret", "appsecret",
                        "clientsecret", "apikey", "password", "authorization", "cookie", "credentials"}
                       for key in item):
                    raise ResultUnknown()
                pending.extend((child, depth + 1) for child in item.values())
            elif isinstance(item, list):
                pending.extend((child, depth + 1) for child in item)
    except (WorkflowError, TypeError, ValueError, RecursionError):
        raise ResultUnknown() from None


def validate_wire_media_receipt(operation, receipt, *, account_fingerprint):
    """Pure local binding check, without claiming the remote media still exists.

    Unlike the mock contract, HTTPS hashes the durable, path-free asset metadata.
    Historical path-based hashes cannot be reconstructed and are not upgraded.
    """
    try:
        kind = operation["kind"]
        metadata = jsonlib.loads(operation["payload"])
        keys = {"simulation", "receipt_protocol", "account_fingerprint", "media_id", "url",
                "status", "payload_hash", "media_id_kind", "media_binding_version"}
        if kind == "inline":
            keys.add("reference_id")
        if (kind not in {"cover", "inline"} or not isinstance(metadata, dict)
                or "path" in metadata or metadata.get("role") != kind
                or metadata.get("scope") != "wechat" or operation["target"] is not None
                or not isinstance(metadata.get("sha256"), str)
                or re.fullmatch(r"[a-f0-9]{64}", metadata["sha256"]) is None
                or fingerprint({"payload": metadata, "target": None}) != operation["payload_hash"]
                or not isinstance(receipt, dict) or set(receipt) != keys
                or receipt.get("simulation") is not False
                or receipt.get("receipt_protocol") != "wechat_draft_https_v1"
                or receipt.get("account_fingerprint") != account_fingerprint
                or receipt.get("media_binding_version") != MEDIA_BINDING_VERSION
                or receipt.get("payload_hash") != fingerprint(metadata)
                or receipt.get("status") != "media_uploaded"):
            raise ResultUnknown()
        _validated(metadata)
        _screen_response(receipt)
        if kind == "cover":
            _opaque_id(receipt["media_id"])
            if (receipt["media_id_kind"] != "wechat_permanent"
                    or receipt["url"] is not None and not _media_url(receipt["url"], wire_mode=True)):
                raise ResultUnknown()
        elif (receipt["media_id"] is not None
                or receipt["media_id_kind"] != "local_inline_reference"
                or not isinstance(receipt["reference_id"], str)
                or re.fullmatch(r"local-inline-[a-f0-9]{32}", receipt["reference_id"]) is None
                or not _media_url(receipt["url"], wire_mode=True)):
            raise ResultUnknown()
        return copy.deepcopy(receipt)
    except (ValueError, TypeError, KeyError, WorkflowError, InvalidPayload):
        raise ResultUnknown() from None


class _APIHTML(_CleanHTML):
    def __init__(self, allowed_urls, *, wire_mode=False, read_mode=False):
        super().__init__(convert_charrefs=True)
        self.allowed_urls = allowed_urls
        self.wire_mode = wire_mode
        self.read_mode = read_mode
        self.image_urls = set()

    def handle_starttag(self, tag, attrs):
        translated = []
        for key, value in attrs:
            if key == "data-src" and self.read_mode:
                # WeChat's readback serializer moves the image address to
                # data-src (live-verified 2026-10-26). On the read path,
                # validate it exactly like src and hand it to the clean
                # check under that name; a tag carrying both spells the
                # source twice and fails the duplicate check, closed.
                key = "src"
            if key == "src":
                if (not _media_url(value, wire_mode=self.wire_mode)
                        or self.allowed_urls is not None and value not in self.allowed_urls):
                    raise InvalidPayload()
                self.image_urls.add(value)
                value = "mock-media://" + hashlib.sha256(value.encode()).hexdigest()[:32]
            translated.append((key, value))
        super().handle_starttag(tag, translated)


def _article(payload, *, allowed_urls=None, allowed_covers=None, wire_mode=False,
             read_mode=False):
    if not isinstance(payload, dict) or set(payload) != _FIELDS:
        raise InvalidPayload()
    # Reuse the credential/JSON checks while validating HTTP-shaped image URLs with
    # a dedicated parser. It accepts only this fake's uploaded media addresses.
    try:
        screen_secrets(payload)
    except (WorkflowError, TypeError, ValueError):
        raise InvalidPayload() from None
    # content_source_url is optional in the official contract ("" means
    # no source link); _validated would reject "" as a non-URL, so the
    # field is excluded here and checked explicitly below.
    checked = {k: v for k, v in payload.items() if k != "content_source_url"}
    checked["content"] = "validated separately"
    _validated(checked)
    # Field limits are the official article contract (see
    # docs/wechat-contract-verification.md): title <= 32 chars, author <= 16
    # chars, digest <= 120 chars, content < 20000 chars and < 1 MB (the local
    # 400 KB byte cap is stricter), content_source_url <= 1 KB.
    for key, maximum in (("title", 32), ("digest", 120), ("author", 16)):
        if not isinstance(payload[key], str) or not payload[key].strip() or len(payload[key]) > maximum:
            raise InvalidPayload()
    if not isinstance(payload["content"], str) or not payload["content"].strip():
        raise InvalidPayload()
    if len(payload["content"]) >= 20_000 or len(payload["content"].encode()) > 400_000:
        raise InvalidPayload()
    source_url = payload["content_source_url"]
    if not isinstance(source_url, str) or len(source_url.encode("utf-8")) > 1024:
        raise InvalidPayload()
    if source_url:
        try:
            https_url(source_url)
        except (WorkflowError, TypeError, ValueError):
            raise InvalidPayload() from None
    (_opaque_id if wire_mode else _identifier)(payload["thumb_media_id"])
    if allowed_covers is not None and payload["thumb_media_id"] not in allowed_covers:
        raise InvalidPayload()
    for key in ("show_cover_pic", "need_open_comment", "only_fans_can_comment"):
        if type(payload[key]) is not int or payload[key] not in (0, 1):
            raise InvalidPayload()
    parser = _APIHTML(allowed_urls, wire_mode=wire_mode, read_mode=read_mode)
    parser.feed(payload["content"])
    parser.close()
    return copy.deepcopy(payload)


def _multipart_named(data, filename, content_type):
    boundary = "wechat-studio-" + hashlib.sha256(data).hexdigest()[:24]
    prefix = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
              f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n').encode()
    return prefix + data + ("\r\n--" + boundary + "--\r\n").encode(), {
        "Content-Type": "multipart/form-data; boundary=" + boundary}


def _multipart(data):
    return _multipart_named(data, "image.png", "image/png")


def _multipart_video(data, description):
    if not isinstance(description, dict) or set(description) != {"title", "introduction"}:
        raise InvalidPayload()
    boundary = "wechat-studio-" + hashlib.sha256(data).hexdigest()[:24]
    if ("\r\n--" + boundary).encode() in data:
        raise InvalidPayload()
    desc = jsonlib.dumps(description, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    head = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
            'filename="video.mp4"\r\nContent-Type: video/mp4\r\n\r\n').encode()
    middle = ("\r\n--" + boundary + '\r\nContent-Disposition: form-data; name="description"\r\n'
              "Content-Type: application/json\r\n\r\n").encode()
    tail = ("\r\n--" + boundary + "--\r\n").encode()
    return head + data + middle + desc + tail, {
        "Content-Type": "multipart/form-data; boundary=" + boundary}


def _multipart_image(body, headers):
    if not isinstance(body, bytes) or len(body) > 5_001_000 or not isinstance(headers, dict):
        raise InvalidPayload()
    content_type = headers.get("Content-Type", "")
    match = re.fullmatch(r"multipart/form-data; boundary=(wechat-studio-[a-f0-9]{24})", content_type)
    if match is None:
        raise InvalidPayload()
    boundary = match[1]
    prefix = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
              'filename="image.png"\r\nContent-Type: image/png\r\n\r\n').encode()
    suffix = ("\r\n--" + boundary + "--\r\n").encode()
    if not body.startswith(prefix) or not body.endswith(suffix):
        raise InvalidPayload()
    data = body[len(prefix):-len(suffix)]
    if len(data) > 5_000_000 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise InvalidPayload()
    _validate_png(data)
    return data


class MockWechatHTTP:
    """A network-free fake of pending WeChat HTTP conventions, persisted in SQLite.

    Faults target draft/add by default, so media can be prepared before exercising
    unknown draft outcomes. Set fault_path explicitly to test another write endpoint.
    ``calls`` contains only method/path/size, never tokens, JSON, filenames or bytes.
    """

    simulation = True
    SCENARIOS = frozenset({"success", "failure", "unknown_after_commit", "unknown_before_commit",
                           "token_expired", "invalid_response"})

    def __init__(self, path, scenario="success", *, fault_path=_ADD, error_code=45009):
        if scenario not in self.SCENARIOS or fault_path not in {_ADD, _UPDATE, _COVER, _INLINE}:
            raise InvalidPayload()
        if type(error_code) is not int:
            raise InvalidPayload()
        self.state = _State(path, """
            CREATE TABLE IF NOT EXISTS mock_api_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS mock_api_media(
                media_id TEXT PRIMARY KEY,kind TEXT NOT NULL,url TEXT NOT NULL,sha256 TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS mock_api_drafts(
                media_id TEXT PRIMARY KEY,article TEXT NOT NULL,revision INTEGER NOT NULL);
        """, namespace="mock_api_")
        with self.state.connect() as db:
            db.execute("INSERT OR IGNORE INTO mock_api_meta VALUES('identity',?)", (uuid.uuid4().hex,))
            self.server_identity = db.execute(
                "SELECT value FROM mock_api_meta WHERE key='identity'").fetchone()[0]
        self.scenario, self.fault_path, self.error_code = scenario, fault_path, error_code
        self.expired = scenario == "token_expired"
        self.calls = []

    def request(self, method, path, *, query=None, json=None, body=None, headers=None):
        if self.simulation is not True or method != "POST" or path not in _ENDPOINTS:
            raise CapabilityUnconfirmed()
        self.calls.append({"method": method, "path": path,
                           "body_bytes": len(body) if isinstance(body, bytes) else 0})
        if path == _TOKEN:
            if json != {"grant_type": "client_credential", "appid": "SIMULATION_ACCOUNT",
                        "secret": "SIMULATION_SECRET", "force_refresh": False}:
                return {"errcode": 40013, "errmsg": "simulation credentials only"}
            self.expired = False
            return {"access_token": SIMULATED_TOKEN, "expires_in": 7200}
        if self.expired:
            return {"errcode": 42001, "errmsg": "simulated token expiry"}
        if not isinstance(query, dict) or query.get("access_token") != SIMULATED_TOKEN:
            return {"errcode": 40014, "errmsg": "simulated invalid token"}
        fault = path == self.fault_path
        if fault and self.scenario == "failure":
            return {"errcode": self.error_code, "errmsg": "simulated rejection"}
        if fault and self.scenario == "unknown_before_commit":
            raise ResultUnknown()
        try:
            with self.state.connect() as db:
                if path == _COVER and query.get("type") == "video":
                    from .wechat_http import _video_parts
                    data, _description = _video_parts(body, headers)
                    mid = "mock-media-" + uuid.uuid4().hex
                    db.execute("INSERT INTO mock_api_media VALUES(?,?,?,?)",
                               (mid, "video", "", hashlib.sha256(data).hexdigest()))
                    response = {"media_id": mid}
                elif path in {_COVER, _INLINE}:
                    if path == _COVER and query.get("type") != "image":
                        raise InvalidPayload()
                    if path == _INLINE:
                        try:
                            data = _multipart_image(body, headers)
                        except InvalidPayload:
                            from .wechat_http import _jpeg_bytes
                            data = _jpeg_bytes(body, headers)
                    else:
                        data = _multipart_image(body, headers)
                    mid, suffix = "mock-media-" + uuid.uuid4().hex, uuid.uuid4().hex
                    url = "https://mmbiz.qpic.cn/mock/" + suffix + "/0"
                    db.execute("INSERT INTO mock_api_media VALUES(?,?,?,?)",
                               (mid, "cover" if path == _COVER else "inline", url,
                                hashlib.sha256(data).hexdigest()))
                    response = {"media_id": mid, "url": url} if path == _COVER else {"url": url}
                elif path in {_ADD, _UPDATE}:
                    if not isinstance(json, dict):
                        raise InvalidPayload()
                    if path == _ADD:
                        if set(json) != {"articles"} or not isinstance(json["articles"], list) or len(json["articles"]) != 1:
                            raise InvalidPayload()
                        article = json["articles"][0]
                        mid = "mock-draft-" + uuid.uuid4().hex
                    else:
                        if set(json) != {"media_id", "index", "articles"} or type(json["index"]) is not int or json["index"] != 0:
                            raise InvalidPayload()
                        mid, article = _identifier(json["media_id"]), json["articles"]
                        if db.execute("SELECT 1 FROM mock_api_drafts WHERE media_id=?", (mid,)).fetchone() is None:
                            return {"errcode": 40007, "errmsg": "simulated missing media"}
                    media = list(db.execute("SELECT media_id,kind,url FROM mock_api_media"))
                    article = _article(article, allowed_urls={r["url"] for r in media},
                                       allowed_covers={r["media_id"] for r in media if r["kind"] == "cover"})
                    db.execute("INSERT INTO mock_api_drafts VALUES(?,?,1) ON CONFLICT(media_id) "
                               "DO UPDATE SET article=excluded.article,revision=revision+1",
                               (mid, canonical(article)))
                    response = {"media_id": mid} if path == _ADD else {"errcode": 0, "errmsg": "ok"}
                elif path == _GET:
                    if not isinstance(json, dict) or set(json) != {"media_id"}:
                        raise InvalidPayload()
                    row = db.execute("SELECT article FROM mock_api_drafts WHERE media_id=?",
                                     (_identifier(json["media_id"]),)).fetchone()
                    return {"news_item": [jsonlib.loads(row[0])]} if row else {
                        "errcode": 40007, "errmsg": "simulated missing media"}
                else:
                    if not isinstance(json, dict) or set(json) != {"offset", "count", "no_content"}:
                        raise InvalidPayload()
                    offset, count = json["offset"], json["count"]
                    if type(offset) is not int or offset < 0 or type(count) is not int or not 1 <= count <= 20 or json["no_content"] != 0:
                        raise InvalidPayload()
                    total = db.execute("SELECT count(*) FROM mock_api_drafts").fetchone()[0]
                    rows = db.execute("SELECT * FROM mock_api_drafts ORDER BY media_id LIMIT ? OFFSET ?",
                                      (count, offset)).fetchall()
                    return {"total_count": total, "item_count": len(rows), "item": [
                        {"media_id": r["media_id"], "update_time": r["revision"],
                         "content": {"news_item": [jsonlib.loads(r["article"])]}}
                        for r in rows]}
        except (InvalidPayload, WorkflowError, TypeError, ValueError):
            return {"errcode": 40002, "errmsg": "simulated invalid payload"}
        if fault and self.scenario == "unknown_after_commit":
            raise ResultUnknown()
        if fault and self.scenario == "invalid_response":
            return {}
        return response


class WechatAPIAdapter:
    """One draft adapter, with strict isolation between mock and gated HTTPS history."""

    simulation = True
    receipt_protocol = "wechat_api_mock_v1"

    def __init__(self, path, *, transport, token_manager=None, access_profile=None):
        from .wechat_http import WechatHTTPS
        from .wechat_tokens import TokenManager

        self._wire_mode = type(transport) is WechatHTTPS
        if self._wire_mode:
            profile = connection_profile(access_profile, require_account=True)
            if (transport.simulation is not False or type(token_manager) is not TokenManager
                    or token_manager._transport is not transport
                    or transport.account_fingerprint != profile["account_fingerprint"]
                    or token_manager.account_fingerprint != profile["account_fingerprint"]):
                raise CapabilityUnconfirmed()
            self._profile = profile
            self._profile_hash = fingerprint(profile)
            self._tokens = token_manager
            self.simulation = False
            self.receipt_protocol = "wechat_draft_https_v1"
        elif (type(transport) is not MockWechatHTTP or transport.simulation is not True
                or token_manager is not None or access_profile is not None):
            raise CapabilityUnconfirmed()
        else:
            self._profile = None
            self._tokens = None
        identity = _identifier(getattr(transport, "server_identity", None))
        self.transport = transport
        self._queries = ContextVar("wechat_query_budget", default=None)
        self.state = _State(path, """
            CREATE TABLE IF NOT EXISTS wc_api_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS wc_api_operations(
                operation_id TEXT PRIMARY KEY,kind TEXT NOT NULL,payload_hash TEXT NOT NULL,
                payload TEXT NOT NULL,target TEXT,state TEXT NOT NULL,before_snapshot TEXT,
                receipt TEXT);
            CREATE TABLE IF NOT EXISTS wc_api_media(
                operation_id TEXT PRIMARY KEY,kind TEXT NOT NULL,receipt TEXT NOT NULL);
        """, namespace="wc_api_")
        with self.state.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(wc_api_operations)")}
            if "attempts" not in columns:
                db.execute("ALTER TABLE wc_api_operations ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            mode = "https" if self._wire_mode else "mock"
            old_mode = db.execute("SELECT value FROM wc_api_meta WHERE key='mode'").fetchone()
            history = db.execute("SELECT 1 FROM wc_api_operations LIMIT 1").fetchone()
            if old_mode is not None and old_mode[0] != mode or old_mode is None and history and self._wire_mode:
                raise CapabilityUnconfirmed()
            db.execute("INSERT OR IGNORE INTO wc_api_meta VALUES('server',?)", (identity,))
            if db.execute("SELECT value FROM wc_api_meta WHERE key='server'").fetchone()[0] != identity:
                raise CapabilityUnconfirmed()
            db.execute("INSERT OR IGNORE INTO wc_api_meta VALUES('mode',?)", (mode,))
            if self._wire_mode:
                db.execute("INSERT OR IGNORE INTO wc_api_meta VALUES('contract',?)", (CONNECTION_VERSION,))
                if db.execute("SELECT value FROM wc_api_meta WHERE key='contract'").fetchone()[0] != CONNECTION_VERSION:
                    raise CapabilityUnconfirmed()
        self.server_identity = identity
        self._token = SIMULATED_TOKEN

    def _check_transport(self, *capabilities):
        from .wechat_http import WechatHTTPS

        if self._wire_mode:
            if (type(self.transport) is not WechatHTTPS or self.transport.simulation is not False
                    or self.simulation is not False or fingerprint(self._profile) != self._profile_hash
                    or self.transport.account_fingerprint != self.server_identity
                    or self.transport.server_identity != self.server_identity
                    or self._tokens.account_fingerprint != self.server_identity
                    or self._tokens._transport is not self.transport):
                raise CapabilityUnconfirmed()
            require_capabilities(self._profile, "stable_token", *capabilities)
            self.transport.check_access()
        elif (type(self.transport) is not MockWechatHTTP or self.transport.simulation is not True
                or self.simulation is not True or self.transport.server_identity != self.server_identity):
            raise CapabilityUnconfirmed()
        try:
            with self.state.connect() as db:
                meta = dict(db.execute("SELECT key,value FROM wc_api_meta"))
            if (meta.get("server") != self.server_identity
                    or meta.get("mode") != ("https" if self._wire_mode else "mock")
                    or self._wire_mode and meta.get("contract") != CONNECTION_VERSION):
                raise CapabilityUnconfirmed()
        except (sqlite3.Error, WorkflowError, OSError):
            raise CapabilityUnconfirmed() from None

    @contextmanager
    def _query_budget(self):
        if not self._wire_mode or self._queries.get() is not None:
            yield
            return
        marker = self._queries.set(self._profile["max_query_requests"])
        try:
            yield
        finally:
            self._queries.reset(marker)

    def _receipt(self, **fields):
        base = {"simulation": self.simulation, "receipt_protocol": self.receipt_protocol}
        if self._wire_mode:
            base["account_fingerprint"] = self.server_identity
        return {**base, **fields}

    def _remote_id(self, value):
        return (_opaque_id if self._wire_mode else _identifier)(value)

    @contextmanager
    def _lock(self):
        import fcntl

        path = reject_symlink_path(str(self.state.path) + ".api.lock")
        with path.open("a") as handle:
            os.chmod(path, 0o600)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise UploadFailure() from None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _call(self, path, *, payload=None, body=None, headers=None, extra_query=None):
        if path not in _ENDPOINTS:
            raise CapabilityUnconfirmed()
        self._check_transport(PATH_CAPABILITY[path])
        with self._query_budget():
            return self._authorized_call(path, payload=payload, body=body, headers=headers, extra_query=extra_query)

    def _authorized_call(self, path, *, payload=None, body=None, headers=None, extra_query=None):
        reading = path in {_GET, _LIST}
        attempts = 2 if self._wire_mode and reading else 1
        for attempt in range(attempts):
            self._check_transport(PATH_CAPABILITY[path])
            if self._wire_mode and reading:
                left = self._queries.get()
                if left is None or left <= 0:
                    raise WechatQueryLimit()
                self._queries.set(left - 1)
            try:
                token = self._tokens.get_token() if self._wire_mode else self._token
            except IPNotWhitelisted:
                # An operator-actionable diagnosis must not be masked as a
                # generic dispatch failure.
                raise
            except AdapterError:
                raise WechatNotDispatched() from None
            query = {} if path == _TOKEN else {"access_token": token, **(extra_query or {})}
            response = self._request_once(path, query=query, payload=payload, body=body, headers=headers)
            code = response.get("errcode", 0)
            if type(code) is not int:
                raise ResultUnknown()
            if code in {40001, 40014, 42001}:
                if self._wire_mode:
                    self._tokens.invalidate(token)
                    if reading and attempt == 0:
                        continue
                raise TokenExpired()
            if code == 40007:
                raise DraftNotFound()
            if code == 40164:
                raise IPNotWhitelisted()
            if code == 45009:
                raise UploadFailure()
            if code:
                raise WechatAPIRejected()
            return response
        raise TokenExpired()

    def _request_once(self, path, *, query, payload, body, headers):
        try:
            response = self.transport.request("POST", path, query=query, json=payload,
                                              body=body, headers=headers)
        except AdapterError:
            raise
        except Exception:
            raise ResultUnknown() from None
        if not isinstance(response, dict):
            raise ResultUnknown()
        if path != _TOKEN:
            _screen_response(response)
        return response

    def refresh_simulated_token(self):
        if self._wire_mode:
            raise CapabilityUnconfirmed()
        response = self._call(_TOKEN, payload={"grant_type": "client_credential",
            "appid": "SIMULATION_ACCOUNT", "secret": "SIMULATION_SECRET", "force_refresh": False})
        if response.get("access_token") != SIMULATED_TOKEN or response.get("expires_in") != 7200:
            raise ResultUnknown()
        self._token = SIMULATED_TOKEN
        return {"status": "simulated_token_refreshed", "simulation": True, "expires_in": 7200}

    def _get_article(self, media_id):
        data = self._call(_GET, payload={"media_id": self._remote_id(media_id)})
        items = data.get("news_item")
        if not isinstance(items, list) or len(items) != 1:
            raise ResultUnknown()
        try:
            return self._read_article(items[0])
        except (InvalidPayload, WorkflowError):
            raise ResultUnknown() from None

    def _read_article(self, value):
        if not self._wire_mode:
            return _article(value)
        if not isinstance(value, dict) or not _FIELDS <= set(value) or len(canonical(value).encode()) > 500_000:
            raise InvalidPayload()
        screen_secrets(value)
        # Read-only extensions never flow back into a write DTO. Missing expected
        # fields remain unverifiable; do not invent default values from a request.
        return _article({k: value[k] for k in _FIELDS}, wire_mode=True, read_mode=True)

    def get_draft(self, media_id):
        article = self._get_article(media_id)
        return self._receipt(media_id=media_id, status="draft_uploaded", payload_hash=fingerprint(article), payload=article)

    def list_drafts(self, offset=0, count=20):
        if type(offset) is not int or offset < 0 or type(count) is not int or not 1 <= count <= 20:
            raise InvalidPayload()
        page = self._call(_LIST, payload={"offset": offset, "count": count, "no_content": 0})
        total, items = page.get("total_count"), page.get("item")
        # The official contract caps the per-call count at 20 (enforced above);
        # total_count is a reported total with no documented ceiling, so a
        # large account must not fail validation here. Scan-level bounds live
        # in _identity_scan (operator profile) and _scan (mock loop guard).
        if (type(total) is not int or total < 0 or not isinstance(items, list)
                or type(page.get("item_count")) is not int or page["item_count"] != len(items)
                or len(items) > count or len(items) > max(0, total - offset)):
            raise ResultUnknown()
        return copy.deepcopy({k: page[k] for k in ("total_count", "item_count", "item")})

    def _scan(self):
        result, offset, expected = {}, 0, None
        while True:
            page = self.list_drafts(offset, 20)
            if expected is not None and page["total_count"] != expected:
                raise ResultUnknown()
            expected = page["total_count"]
            if expected and not page["item"] and offset < expected:
                raise ResultUnknown()
            for item in page["item"]:
                try:
                    mid = self._remote_id(item["media_id"])
                    articles = item["content"]["news_item"]
                    if not isinstance(articles, list) or len(articles) != 1 or mid in result:
                        raise ResultUnknown()
                    listed = self._read_article(articles[0])
                except (KeyError, TypeError, InvalidPayload, WorkflowError):
                    raise ResultUnknown() from None
                report = compare_draft(listed, self._get_article(mid))
                if not report["matched"]:
                    raise ResultUnknown()
                result[mid] = _SNAPSHOT_PREFIX + report["hashes"]["observed_normalized"]
            offset += len(page["item"])
            if offset >= expected:
                return result
            if offset > 2000:
                raise ResultUnknown()

    def _snapshot(self):
        if self._wire_mode:
            first, second = self._identity_scan(), self._identity_scan()
            if first != second:
                raise ResultUnknown()
            return {"version": "wechat-id-snapshot-v1", "ids": first,
                    "account_fingerprint": self.server_identity}
        first, second = self._scan(), self._scan()
        if first != second:
            raise ResultUnknown()
        return first

    def _identity_scan(self):
        ids, offset, expected = [], 0, None
        while True:
            page = self._call(_LIST, payload={"offset": offset, "count": 20, "no_content": 1})
            total, items = page.get("total_count"), page.get("item")
            if (type(total) is not int or not 0 <= total <= self._profile["max_scan_items"]
                    or not isinstance(items, list) or len(items) > 20
                    or page.get("item_count") != len(items) or type(page.get("item_count")) is not int
                    or expected is not None and expected != total or len(items) > max(0, total - offset)):
                raise ResultUnknown()
            expected = total
            for item in items:
                if not isinstance(item, dict):
                    raise ResultUnknown()
                mid = self._remote_id(item.get("media_id"))
                if mid in ids:
                    raise ResultUnknown()
                ids.append(mid)
            offset += len(items)
            if offset == total:
                return sorted(ids)
            if not items:
                raise ResultUnknown()

    def _row(self, operation_id):
        with self.state.connect() as db:
            row = db.execute("SELECT * FROM wc_api_operations WHERE operation_id=?",
                             (_identifier(operation_id),)).fetchone()
        return dict(row) if row else None

    def _mark(self, operation_id, state, *, receipt=None, snapshot=None):
        with self.state.connect() as db:
            db.execute("UPDATE wc_api_operations SET state=?,receipt=COALESCE(?,receipt),"
                       "before_snapshot=COALESCE(?,before_snapshot) WHERE operation_id=?",
                       (state, canonical(receipt) if receipt is not None else None,
                        canonical(snapshot) if snapshot is not None else None, operation_id))

    def _draft_payload(self, payload):
        with self.state.connect() as db:
            saved = [dict(r) for r in db.execute("SELECT * FROM wc_api_media")]
        if self._wire_mode:
            payload = _article(payload, wire_mode=True)
            parser = _APIHTML(None, wire_mode=True)
            parser.feed(payload["content"])
            parser.close()

            def referenced(raw):
                try:
                    receipt = jsonlib.loads(raw) if raw is not None else None
                    return isinstance(receipt, dict) and (
                        receipt.get("media_id") == payload["thumb_media_id"]
                        or receipt.get("url") in parser.image_urls)
                except (ValueError, TypeError, RecursionError):
                    return False

            with self.state.connect() as db:
                operations = {r["operation_id"]: dict(r) for r in db.execute(
                    "SELECT * FROM wc_api_operations WHERE kind IN ('cover','inline')")}
            relevant = {key for key, row in operations.items() if referenced(row["receipt"])}
            relevant.update(row["operation_id"] for row in saved if referenced(row["receipt"]))
            media = []
            for operation_id in relevant:
                operation = operations.get(operation_id)
                if operation is None or operation["state"] != "committed":
                    raise ResultUnknown()
                media.append((operation["kind"], self._verified_media_receipt(operation)))
        else:
            media = [(r["kind"], jsonlib.loads(r["receipt"])) for r in saved]
        return _article(payload, allowed_urls={r["url"] for _, r in media if r.get("url")},
                        allowed_covers={r["media_id"] for k, r in media if k == "cover"}, wire_mode=self._wire_mode)

    def _verified_media_receipt(self, row):
        """Validate both local copies before reusing a media acknowledgement."""
        try:
            receipt = validate_wire_media_receipt(
                row, jsonlib.loads(row["receipt"]), account_fingerprint=self.server_identity)
            with self.state.connect() as db:
                media = db.execute("SELECT * FROM wc_api_media WHERE operation_id=?",
                                   (row["operation_id"],)).fetchone()
            if (media is None or media["kind"] != row["kind"]
                    or canonical(jsonlib.loads(media["receipt"])) != canonical(receipt)):
                raise ResultUnknown()
            return receipt
        except (AdapterError, ValueError, TypeError, KeyError, WorkflowError):
            self._mark(row["operation_id"], "unknown")
            raise ResultUnknown() from None

    def _check_update_target(self, operation_id, target):
        """A local lock cannot cancel a previously dispatched remote write."""
        with self.state.connect() as db:
            pending = db.execute(
                "SELECT operation_id,kind,target,receipt FROM wc_api_operations "
                "WHERE operation_id!=? AND kind IN ('create','update') "
                "AND state IN ('executing','verifying','unknown')", (operation_id,)).fetchall()
        for prior in pending:
            if prior["kind"] == "update" and prior["target"] == target:
                raise WechatTargetBusy()
            if prior["receipt"] is not None:
                try:
                    receipt = jsonlib.loads(prior["receipt"])
                    if not isinstance(receipt, dict):
                        raise ResultUnknown()
                    if receipt.get("media_id") == target:
                        raise WechatTargetBusy()
                except (ValueError, TypeError):
                    raise ResultUnknown() from None

    def _check_update_baseline(self, row, target):
        """Keep the first observed base immutable; this is not server-side CAS.

        A later remote writer can still race the final GET and POST. Callers must
        coordinate a single-writer window; retry checks only detect changes that
        are already visible before dispatch.
        """
        baseline = None
        if row["before_snapshot"] is not None:
            try:
                baseline = jsonlib.loads(row["before_snapshot"])
                if (not isinstance(baseline, dict)
                        or baseline.get("version") != "wechat-id-snapshot-v1"
                        or baseline.get("account_fingerprint") != self.server_identity
                        or baseline.get("ids") != [target]
                        or baseline.get("before_normalization_version") != READBACK_VERSION
                        or any(not isinstance(baseline.get(key), str)
                               or re.fullmatch(r"[a-f0-9]{64}", baseline[key]) is None
                               for key in ("before_hash", "before_normalized_hash"))):
                    raise ResultUnknown()
            except (ValueError, TypeError, KeyError):
                raise ResultUnknown() from None
        elif row["state"] != "not_dispatched" or row["attempts"] != 0:
            # A historical attempt with no comparable base cannot be upgraded to
            # a fresh authorization to overwrite the current draft.
            raise ResultUnknown()
        current = self._get_article(target)
        proof = compare_draft(current, current)
        if not proof["matched"]:
            raise ResultUnknown()
        normalized = proof["hashes"]["observed_normalized"]
        if baseline is not None:
            if normalized != baseline["before_normalized_hash"]:
                raise WechatUpdateConflict()
            return
        baseline = {"version": "wechat-id-snapshot-v1", "ids": [target],
                    "before_hash": fingerprint(current), "before_normalized_hash": normalized,
                    "before_normalization_version": READBACK_VERSION,
                    "account_fingerprint": self.server_identity}
        # Persist the first base before reserving an attempt or attempting a write.
        self._mark(row["operation_id"], row["state"], snapshot=baseline)

    def _execute(self, kind, payload, operation_id, call, *, target=None):
        operation_id = _identifier(operation_id)
        hashed = fingerprint({"payload": payload, "target": target})
        required = {"cover": ("cover_upload",), "inline": ("inline_upload",),
                    "video": ("cover_upload",),
                    "create": ("draft_create", "draft_read", "draft_list"),
                    "update": ("draft_update", "draft_read")}[kind]
        self._check_transport(*required)
        with self._lock(), self._query_budget():
            row = self._row(operation_id)
            if row:
                if row["kind"] != kind or row["payload_hash"] != hashed:
                    raise IdempotencyConflict()
                if row["state"] == "committed":
                    if self._wire_mode and kind in {"create", "update"}:
                        return self._verified_known_receipt(row)
                    if self._wire_mode and kind in {"cover", "inline"}:
                        return self._verified_media_receipt(row)
                    return jsonlib.loads(row["receipt"])
                if row["state"] not in {"not_dispatched", "failed", "token_expired"}:
                    raise ResultUnknown()
            if self._wire_mode and kind == "update":
                self._check_update_target(operation_id, target)
            if row is None:
                with self.state.connect() as db:
                    if self._wire_mode and db.execute(
                            "SELECT 1 FROM wc_api_operations WHERE kind=? AND payload_hash=? LIMIT 1",
                            (kind, hashed)).fetchone():
                        raise IdempotencyConflict()
                    if self._wire_mode and kind in {"cover", "inline"}:
                        # Changing a task or asset ID is not proof an ambiguous
                        # upload failed. Guard the actual bytes, not just metadata.
                        for prior in db.execute("SELECT payload FROM wc_api_operations WHERE kind=?", (kind,)):
                            try:
                                if jsonlib.loads(prior[0]).get("sha256") == payload["sha256"]:
                                    raise IdempotencyConflict()
                            except (ValueError, TypeError, KeyError, AttributeError):
                                raise ResultUnknown() from None
                    db.execute("INSERT INTO wc_api_operations(operation_id,kind,payload_hash,payload,target,state,before_snapshot,receipt) "
                               "VALUES(?,?,?,?,?,'not_dispatched',NULL,NULL)",
                               (operation_id, kind, hashed, canonical(payload), target))
            maximum = self._profile["max_write_attempts"] if self._wire_mode else 3
            if self._row(operation_id)["attempts"] >= maximum:
                raise WechatRetryLimit()
            try:
                if self._wire_mode and kind == "update":
                    self._check_update_baseline(self._row(operation_id), target)
                    snapshot = None  # Existing baseline must never be overwritten.
                else:
                    snapshot = self._snapshot() if kind in {"create", "update"} else {}
            except AdapterError:
                # Do not relabel a prior failed/token-rejected attempt or replace
                # its original baseline merely because this retry could not read.
                if not (self._wire_mode and kind == "update"):
                    self._mark(operation_id, "not_dispatched")
                raise
            with self.state.connect() as db:
                saved = db.execute("SELECT attempts FROM wc_api_operations WHERE operation_id=?", (operation_id,)).fetchone()
                if saved[0] >= maximum:
                    raise WechatRetryLimit()
                db.execute("UPDATE wc_api_operations SET attempts=attempts+1 WHERE operation_id=?", (operation_id,))
            self._mark(operation_id, "executing", snapshot=snapshot)
            try:
                receipt = call()
                self._mark(operation_id, "verifying", receipt=receipt)
                if self._wire_mode and kind in {"cover", "inline"}:
                    validate_wire_media_receipt(self._row(operation_id), receipt,
                                               account_fingerprint=self.server_identity)
                if kind in {"create", "update"}:
                    if self._wire_mode and kind == "create":
                        self._check_create_identity(self._row(operation_id), receipt["media_id"])
                    report = compare_draft(payload, self._get_article(receipt["media_id"]))
                    if not report["matched"]:
                        raise ResultUnknown()
                    receipt["readback"] = report
            except WechatNotDispatched:
                if self._row(operation_id)["state"] == "verifying":
                    self._mark(operation_id, "unknown")
                    raise ResultUnknown() from None
                self._mark(operation_id, "not_dispatched")
                raise
            except TokenExpired:
                # A token error on a follow-up get is ambiguous after a successful write.
                if self._row(operation_id)["state"] == "verifying":
                    self._mark(operation_id, "unknown")
                    raise ResultUnknown() from None
                self._mark(operation_id, "token_expired")
                raise
            except (UploadFailure, WechatAPIRejected, DraftNotFound, IPNotWhitelisted) as error:
                if self._row(operation_id)["state"] == "verifying":
                    self._mark(operation_id, "unknown")
                    raise ResultUnknown() from None
                state = "rejected" if self._wire_mode and isinstance(error, WechatAPIRejected) else "failed"
                self._mark(operation_id, state)
                raise
            except Exception:
                self._mark(operation_id, "unknown")
                raise ResultUnknown() from None
            if kind in {"cover", "inline"}:
                with self.state.connect() as db:
                    db.execute("UPDATE wc_api_operations SET state='committed',receipt=? "
                               "WHERE operation_id=?", (canonical(receipt), operation_id))
                    db.execute("INSERT OR REPLACE INTO wc_api_media VALUES(?,?,?)",
                               (operation_id, kind, canonical(receipt)))
            else:
                self._mark(operation_id, "committed", receipt=receipt)
            return receipt

    def upload_media(self, asset, operation_id):
        if not isinstance(asset, dict) or asset.get("role") not in ("cover", "inline"):
            raise InvalidPayload()
        try:
            validate_assets([{**asset, "role": "cover"}])
            path = reject_symlink_path(asset["path"])
            with path.open("rb") as stream:
                data = stream.read(5_000_001)
            if len(data) > 5_000_000 or hashlib.sha256(data).hexdigest() != asset["sha256"]:
                raise InvalidPayload()
        except (WorkflowError, OSError, KeyError, TypeError):
            raise InvalidPayload() from None
        # The official uploadimg contract accepts images below 1 MB only;
        # permanent-material images may be larger (locally capped at 5 MB).
        if asset["role"] == "inline" and len(data) >= 1_000_000:
            raise InvalidPayload()
        body, headers = _multipart(data)
        kind = asset["role"]
        metadata = _validated({k: v for k, v in asset.items() if k != "path"})

        def upload():
            response = self._call(_COVER if kind == "cover" else _INLINE, body=body, headers=headers,
                                  extra_query={"type": "image"} if kind == "cover" else None)
            url = response.get("url")
            if not (self._wire_mode and kind == "cover" and url is None) and not _media_url(url, wire_mode=self._wire_mode):
                raise ResultUnknown()
            if kind == "cover":
                mid = self._remote_id(response.get("media_id"))
            else:
                mid = None if self._wire_mode else "mock-media-" + fingerprint(response)[:32]
            receipt = self._receipt(media_id=mid, url=url, status="media_uploaded",
                                    payload_hash=fingerprint(metadata if self._wire_mode else asset),
                                    media_id_kind="wechat_permanent" if kind == "cover" else "local_inline_reference")
            if self._wire_mode:
                receipt["media_binding_version"] = MEDIA_BINDING_VERSION
            if self._wire_mode and kind == "inline":
                receipt["reference_id"] = "local-inline-" + fingerprint(response)[:32]
            return receipt

        return self._execute(kind, metadata, operation_id, upload)

    def upload_cover(self, asset, operation_id):
        if not isinstance(asset, dict) or asset.get("role") != "cover":
            raise InvalidPayload()
        return self.upload_media(asset, operation_id)

    def upload_inline_image(self, asset, operation_id):
        if not isinstance(asset, dict) or asset.get("role") != "inline":
            raise InvalidPayload()
        return self.upload_media(asset, operation_id)

    def upload_body_image(self, data, filename, content_type, operation_id):
        """Upload one original jpg/png for article HTML via uploadimg.

        Callers enforce the official below-1MB limit before this method. PNG
        bytes still pass the existing structural check; JPEG is forwarded
        after a header and footer check, without a general image decoder.
        """
        if (not isinstance(data, bytes) or len(data) >= 1_000_000
                or filename not in {"image.png", "image.jpg"}
                or content_type not in {"image/png", "image/jpeg"}):
            raise InvalidPayload()
        if filename == "image.png":
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise InvalidPayload()
            try:
                _validate_png(data)
            except WorkflowError:
                raise InvalidPayload() from None
            body, headers = _multipart(data)
        else:
            if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
                raise InvalidPayload()
            body, headers = _multipart_named(data, "image.jpg", "image/jpeg")
        metadata = {"role": "inline", "scope": "wechat",
                    "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

        def upload():
            response = self._call(_INLINE, body=body, headers=headers)
            url = response.get("url")
            if not _media_url(url, wire_mode=self._wire_mode):
                raise ResultUnknown()
            mid = None if self._wire_mode else "mock-media-" + fingerprint(response)[:32]
            receipt = self._receipt(media_id=mid, url=url, status="media_uploaded",
                                    payload_hash=fingerprint(metadata),
                                    media_id_kind="local_inline_reference")
            if self._wire_mode:
                receipt["media_binding_version"] = MEDIA_BINDING_VERSION
                receipt["reference_id"] = "local-inline-" + fingerprint(response)[:32]
            return receipt

        return self._execute("inline", metadata, operation_id, upload)

    def upload_video(self, data, title, introduction, operation_id):
        """Upload one original MP4 as permanent video material. Failure is the caller's to ignore."""
        if (not isinstance(data, bytes) or not data or len(data) > 10_000_000
                or b"ftyp" not in data[:64] or not isinstance(title, str) or not title.strip()
                or not isinstance(introduction, str) or not introduction.strip()):
            raise InvalidPayload()
        description = {"title": title.strip()[:64], "introduction": introduction.strip()[:120]}
        body, headers = _multipart_video(data, description)
        metadata = {"role": "video", "scope": "wechat",
                    "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

        def upload():
            response = self._call(_COVER, body=body, headers=headers, extra_query={"type": "video"})
            mid = self._remote_id(response.get("media_id"))
            return self._receipt(media_id=mid, url=None, status="media_uploaded",
                                 payload_hash=fingerprint(metadata),
                                 media_id_kind="wechat_permanent")

        return self._execute("video", metadata, operation_id, upload)

    def create_draft(self, payload, operation_id):
        payload = self._draft_payload(payload)

        def create():
            response = self._call(_ADD, payload={"articles": [payload]})
            return self._receipt(media_id=self._remote_id(response.get("media_id")),
                                 status="draft_uploaded", payload_hash=fingerprint(payload))

        return self._execute("create", payload, operation_id, create)

    def update_draft(self, media_id, payload, operation_id):
        media_id, payload = self._remote_id(media_id), self._draft_payload(payload)

        def update():
            response = self._call(_UPDATE, payload={"media_id": media_id, "index": 0, "articles": payload})
            if response.get("errcode") != 0:
                raise ResultUnknown()
            return self._receipt(media_id=media_id, status="draft_uploaded", payload_hash=fingerprint(payload))

        return self._execute("update", payload, operation_id, update, target=media_id)

    def find_operation(self, operation_id):
        if self._wire_mode:
            self._check_transport()
        with self._lock(), self._query_budget():
            row = self._row(operation_id)
            # Missing durable history cannot prove that a previous write never happened.
            if row is None:
                return {"status": "unknown"}
            if self._wire_mode:
                return self._find_real_operation(row)
            if row["state"] == "committed":
                receipt = jsonlib.loads(row["receipt"])
                if row["kind"] in {"create", "update"}:
                    try:
                        report = compare_draft(jsonlib.loads(row["payload"]),
                                               self._get_article(receipt["media_id"]))
                    except TokenExpired:
                        raise
                    except AdapterError:
                        return {"status": "unknown"}
                    if not report["matched"]:
                        self._mark(operation_id, "unknown")
                        return {"status": "unknown"}
                    receipt["readback"] = report
                    self._mark(operation_id, "committed", receipt=receipt)
                return {"status": "found", "receipt": receipt}
            if row["state"] in {"not_dispatched", "failed", "token_expired"}:
                return {"status": "absent"}
            if row["kind"] not in {"create", "update"} or row["before_snapshot"] is None:
                return {"status": "unknown"}
            before = jsonlib.loads(row["before_snapshot"])
            # Previous versions stored raw hashes. Do not silently reinterpret them
            # as normalized proof; preserve the operation for explicit reconciliation.
            if any(not isinstance(value, str) or not value.startswith(_SNAPSHOT_PREFIX)
                   for value in before.values()):
                return {"status": "unknown"}
            expected = jsonlib.loads(row["payload"])
            desired = compare_draft(expected, expected)
            if not desired["matched"]:
                return {"status": "unknown"}
            desired_hash = _SNAPSHOT_PREFIX + desired["hashes"]["expected_normalized"]
            try:
                current = self._snapshot()
            except TokenExpired:
                raise
            except AdapterError:
                return {"status": "unknown"}
            if row["kind"] == "create":
                matches = [mid for mid, hashed in current.items() if hashed == desired_hash]
                if len(matches) != 1 or matches[0] in before:
                    return {"status": "unknown"}
                mid = matches[0]
            else:
                mid = row["target"]
                # An unchanged update cannot establish whether an ambiguous request ran.
                if current.get(mid) != desired_hash or before.get(mid) == desired_hash:
                    return {"status": "unknown"}
            try:
                report = compare_draft(expected, self._get_article(mid))
            except TokenExpired:
                raise
            except AdapterError:
                return {"status": "unknown"}
            if not report["matched"]:
                return {"status": "unknown"}
            receipt = {"media_id": mid, "status": "draft_uploaded", "simulation": True,
                       "receipt_protocol": self.receipt_protocol, "payload_hash": fingerprint(expected),
                       "readback": report,
                       "reconciled_by": "complete_stable_list_and_get_content_hash"}
            self._mark(operation_id, "committed", receipt=receipt)
            return {"status": "found", "receipt": receipt}

    def _expected_operation(self, row):
        try:
            payload = jsonlib.loads(row["payload"])
            if fingerprint({"payload": payload, "target": row["target"]}) != row["payload_hash"]:
                raise ResultUnknown()
            if row["kind"] in {"create", "update"}:
                return _article(payload, wire_mode=True)
            return payload
        except (ValueError, KeyError, TypeError, WorkflowError, InvalidPayload):
            raise ResultUnknown() from None

    def _verified_known_receipt(self, row):
        """A saved acknowledged ID permits direct GET; a cached report is not proof."""
        try:
            expected = self._expected_operation(row)
            receipt = jsonlib.loads(row["receipt"])
            if (not isinstance(receipt, dict) or receipt.get("simulation") is not False
                    or receipt.get("receipt_protocol") != self.receipt_protocol
                    or receipt.get("account_fingerprint") != self.server_identity
                    or receipt.get("payload_hash") != fingerprint(expected)
                    or receipt.get("status") != "draft_uploaded"):
                raise ResultUnknown()
            mid = self._remote_id(receipt.get("media_id"))
            if row["kind"] == "update" and mid != row["target"]:
                raise ResultUnknown()
            if row["kind"] == "create":
                self._check_create_identity(row, mid)
            report = compare_draft(expected, self._get_article(mid))
            if not report["matched"]:
                raise ResultUnknown()
        except (AdapterError, ValueError, TypeError, WorkflowError):
            self._mark(row["operation_id"], "unknown")
            raise ResultUnknown() from None
        receipt["readback"] = report
        receipt.setdefault("reconciled_by", "acknowledged_id_and_current_get")
        receipt["last_verification"] = "acknowledged_id_and_current_get"
        self._mark(row["operation_id"], "committed", receipt=receipt)
        return receipt

    def _check_create_identity(self, row, media_id):
        try:
            snapshot = jsonlib.loads(row["before_snapshot"])
            if (not isinstance(snapshot, dict) or snapshot.get("version") != "wechat-id-snapshot-v1"
                    or snapshot.get("account_fingerprint") != self.server_identity
                    or not isinstance(snapshot.get("ids"), list)
                    or media_id in snapshot["ids"]):
                raise ResultUnknown()
        except (ValueError, KeyError, TypeError):
            raise ResultUnknown() from None

    def _find_real_operation(self, row):
        try:
            expected = self._expected_operation(row)
            if row["state"] in {"not_dispatched", "failed", "token_expired"}:
                return {"status": "absent", "reason": "durable_local_proof_of_no_accepted_write"}
            if row["state"] == "rejected":
                return {"status": "unknown", "reason": "rejected_operation_requires_review"}
            if row["kind"] not in {"create", "update"}:
                if row["state"] == "committed":
                    return {"status": "found", "receipt": self._verified_media_receipt(row),
                            "current_remote_status_verified": False}
                return {"status": "unknown", "reason": "media_write_cannot_be_inferred_from_drafts"}
            if row["receipt"] is not None:
                return {"status": "found", "receipt": self._verified_known_receipt(row)}
            self._check_transport("draft_read")
            before = jsonlib.loads(row["before_snapshot"]) if row["before_snapshot"] is not None else None
            if (not isinstance(before, dict) or before.get("version") != "wechat-id-snapshot-v1"
                    or before.get("account_fingerprint") != self.server_identity
                    or not isinstance(before.get("ids"), list)):
                return {"status": "unknown", "reason": "missing_or_incompatible_snapshot"}
            old_ids = {self._remote_id(mid) for mid in before["ids"]}
            if row["kind"] == "create":
                current = self._snapshot()
                ids = [mid for mid in current["ids"] if mid not in old_ids]
            else:
                ids = [self._remote_id(row["target"])]
            candidates = []
            for mid in ids:
                report = compare_draft(expected, self._get_article(mid))
                if report["matched"]:
                    candidates.append({"media_id": mid, "normalized_hash": report["hashes"]["observed_normalized"]})
            # Other writers can create the same article, even when one NEW match
            # exists. Never turn that heuristic into ownership or retry permission.
            return {"status": "unknown", "reason": "human_confirmation_required",
                    "candidates": candidates, "candidate_count": len(candidates),
                    "account_fingerprint": self.server_identity}
        except (AdapterError, WorkflowError, ValueError, KeyError, TypeError):
            self._mark(row["operation_id"], "unknown")
            return {"status": "unknown", "reason": "readback_unconfirmed"}

    def confirm_unknown_draft(self, operation_id, media_id, confirmation):
        """Bind a human-checked existing draft. This never creates/updates/uploads."""
        if not self._wire_mode:
            raise CapabilityUnconfirmed()
        operation_id, media_id = _identifier(operation_id), self._remote_id(media_id)
        try:
            screen_secrets(confirmation)
        except WorkflowError:
            raise InvalidPayload() from None
        if (not isinstance(confirmation, dict) or set(confirmation) != {
                "reviewer", "confirmed", "account_fingerprint", "expected_payload_hash"}
                or confirmation["confirmed"] is not True
                or not isinstance(confirmation["reviewer"], str)
                or not 1 <= len(confirmation["reviewer"].strip()) <= 100
                or confirmation["account_fingerprint"] != self.server_identity):
            raise InvalidPayload()
        with self._lock(), self._query_budget():
            row = self._row(operation_id)
            if (row is None or row["kind"] not in {"create", "update"}
                    or row["state"] not in {"executing", "verifying", "unknown"}
                    or row["payload_hash"] != confirmation["expected_payload_hash"]):
                raise ResultUnknown()
            result = self._find_real_operation(row)
            if result["status"] == "found":
                if result["receipt"]["media_id"] != media_id:
                    raise ResultUnknown()
                return result["receipt"]
            if media_id not in {item["media_id"] for item in result.get("candidates", [])}:
                raise ResultUnknown()
            expected = self._expected_operation(row)
            report = compare_draft(expected, self._get_article(media_id))
            if not report["matched"]:
                raise ResultUnknown()
            receipt = self._receipt(media_id=media_id, status="draft_uploaded", payload_hash=fingerprint(expected),
                readback=report, reconciled_by="human_verified_existing_draft",
                human_confirmation={"reviewer": confirmation["reviewer"].strip(),
                                    "confirmed_at": now_iso(),
                                    "expected_payload_hash": row["payload_hash"]})
            self._mark(operation_id, "committed", receipt=receipt)
            return receipt
