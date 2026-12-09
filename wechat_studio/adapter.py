"""Draft-only adapter boundary; the implementation below never uses the network.

Official reference pages (contract verified 2026-10-25; see
docs/wechat-contract-verification.md):
https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html
https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_getdraft.html
https://developers.weixin.qq.com/doc/service/api/material/permanent/api_addmaterial.html

Media upload, draft creation/update and draft lookup are separate concepts. A draft
receipt is not publication or mass-send success. Actual account eligibility, current
interface permissions, media limits, AI labeling and originality requirements must
be checked against the account console and current official documentation before a
live adapter can exist. Account type alone is not evidence of a specific permission.
No publication, mass-send, browser login, credential loading or token refresh exists.
"""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from html.parser import HTMLParser
from typing import Protocol

from .safety import WorkflowError, canonical, https_url, reject_symlink_path, screen_secrets


class AdapterError(Exception):
    """Only a fixed code crosses the adapter boundary, never external error text."""

    code = "adapter_error"

    def __init__(self, *_discarded, **_discarded_kwargs):
        super().__init__(self.code)


class UploadFailure(AdapterError):
    code = "upload_failed"


class ResultUnknown(AdapterError):
    code = "result_unknown"


class TokenExpired(AdapterError):
    code = "token_expired"


class IPNotWhitelisted(AdapterError):
    """The platform rejected the caller's source IP (official errcode 40164).

    Kept distinct from generic request failures so an operator can diagnose
    the whitelist problem instead of chasing credentials or quotas.
    """

    code = "wechat_ip_not_whitelisted"


class CapabilityUnconfirmed(AdapterError):
    code = "live_capability_unconfirmed"


class InvalidPayload(AdapterError):
    code = "invalid_adapter_payload"


class IdempotencyConflict(AdapterError):
    code = "operation_payload_conflict"


class DraftNotFound(AdapterError):
    code = "draft_not_found"


class WechatAdapter(Protocol):
    def upload_media(self, asset: dict, operation_id: str) -> dict: ...
    def create_draft(self, payload: dict, operation_id: str) -> dict: ...
    def update_draft(self, media_id: str, payload: dict, operation_id: str) -> dict: ...
    def find_operation(self, operation_id: str) -> dict: ...
    def get_draft(self, media_id: str) -> dict: ...


_TAGS = frozenset("section p h1 h2 h3 h4 h5 h6 span strong b em i u s br hr ul ol li "
                  "blockquote pre code a img figure figcaption table thead tbody tr th td".split())
_ATTRS = frozenset("style title alt width height href src rel target".split())
_CSS = frozenset("color background-color font-size font-weight font-family font-style "
                 "line-height letter-spacing text-align text-decoration white-space "
                 "word-break overflow-wrap margin margin-top margin-right margin-bottom "
                 "margin-left padding padding-top padding-right padding-bottom padding-left "
                 "border border-top border-right border-bottom border-left border-color "
                 "border-width border-style border-radius display width height max-width "
                 "min-width max-height box-sizing vertical-align list-style-type".split())


class _CleanHTML(HTMLParser):
    """Validate an already-cleaned fragment; refuse dirty HTML instead of repairing it."""

    def handle_starttag(self, tag, attrs):
        if tag not in _TAGS:
            raise InvalidPayload()
        if len({key for key, _ in attrs}) != len(attrs):
            raise InvalidPayload()
        for key, value in attrs:
            if key not in _ATTRS or value is None:
                raise InvalidPayload()
            if key == "src":
                # Mock image addresses cannot resolve to an external network resource.
                if tag != "img" or not re.fullmatch(r"mock-media://[a-f0-9]{32}", value):
                    raise InvalidPayload()
            elif key == "href":
                if tag != "a":
                    raise InvalidPayload()
                _safe_https(value)
            elif key == "style":
                _safe_style(value)
            elif key in ("width", "height"):
                if not re.fullmatch(r"[0-9]{1,4}%?", value):
                    raise InvalidPayload()
            elif key == "target" and value not in ("_blank", "_self"):
                raise InvalidPayload()
            elif key == "rel" and not set(value.split()) <= {"noopener", "noreferrer", "nofollow"}:
                raise InvalidPayload()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag not in _TAGS:
            raise InvalidPayload()

    def handle_comment(self, data):
        raise InvalidPayload()

    def handle_decl(self, decl):
        raise InvalidPayload()

    def unknown_decl(self, data):
        raise InvalidPayload()

    def handle_pi(self, data):
        raise InvalidPayload()


def _safe_style(value):
    if re.search(r"[\\<>@]|/\*|url\s*\(|expression|behavior|binding", value, re.I):
        raise InvalidPayload()
    for declaration in value.split(";"):
        if not declaration.strip():
            continue
        name, sep, content = declaration.partition(":")
        if not sep or name.strip().lower() not in _CSS or not content.strip():
            raise InvalidPayload()
        if not re.fullmatch(r"[a-zA-Z0-9#.,% ()/'\"!\-]+", content.strip()):
            raise InvalidPayload()


def _safe_https(value):
    try:
        https_url(value)
    except (WorkflowError, TypeError, ValueError):
        raise InvalidPayload() from None


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value):
        raise InvalidPayload()
    return value


def _validated(value):
    """Bounded plain JSON only; callers must first review content and media rights."""
    if not isinstance(value, dict):
        raise InvalidPayload()
    try:
        serialized = canonical(value)
        screen_secrets(value)
    except (TypeError, ValueError, RecursionError):
        raise InvalidPayload() from None
    if len(serialized.encode()) > 500_000:
        raise InvalidPayload()

    def visit(item, depth=0, field=""):
        if depth > 12:
            raise InvalidPayload()
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str) or key.lower() in {
                    "access_token", "token", "appsecret", "password", "api_key", "authorization",
                    "client_secret", "secret", "credentials", "cookie", "cookies",
                }:
                    raise InvalidPayload()
                visit(child, depth + 1, key.lower())
        elif isinstance(item, list):
            for child in item:
                visit(child, depth + 1, field)
        elif isinstance(item, str):
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", item):
                raise InvalidPayload()
            if field in {"content", "html", "body_html"}:
                parser = _CleanHTML(convert_charrefs=True)
                try:
                    parser.feed(item)
                    parser.close()
                except (ValueError, AssertionError):
                    raise InvalidPayload() from None
            elif re.search(r"<\s*(?:script|iframe|object|embed|svg)\b|javascript\s*:", item, re.I):
                raise InvalidPayload()
            if field in {"content_source_url", "source_url", "url", "license_url"}:
                _safe_https(item)
        elif item is not None and not isinstance(item, (bool, int, float)):
            raise InvalidPayload()

    visit(value)
    return json.loads(serialized)


class MockWechatAdapter:
    """Persistent offline fake with atomic, payload-bound operation idempotency.

    Unknown-before-commit writes a local reconciliation marker, not media/a draft.
    That marker survives a restart and remains unknown; switching scenario cannot
    authorize another write. Unknown-after-commit can be reconciled with a lookup.
    Media metadata is fingerprinted only: local asset paths never enter receipts or
    this adapter's database. No raw external exceptions are included in responses.
    """

    SCENARIOS = frozenset({"success", "failure", "unknown_after_commit",
                           "unknown_before_commit", "token_expired"})

    def __init__(self, path, scenario="success"):
        if scenario not in self.SCENARIOS:
            raise InvalidPayload()
        try:
            self.path = reject_symlink_path(path)
        except WorkflowError:
            raise InvalidPayload() from None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.scenario = scenario
        with self._connect() as db:
            # Refuse an unrelated state database before creating any mock tables.
            # This guard also protects an accidental path to an existing X database.
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if any(not row[0].startswith(("mock_", "wc_", "sqlite_")) for row in tables):
                raise InvalidPayload()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS mock_operations (
                    operation_id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    payload_hash TEXT NOT NULL, state TEXT NOT NULL,
                    receipt TEXT
                );
                CREATE TABLE IF NOT EXISTS mock_media (
                    media_id TEXT PRIMARY KEY, receipt TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mock_drafts (
                    media_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    receipt TEXT NOT NULL
                );
            """)
        self.path.chmod(0o600)

    @contextmanager
    def _connect(self):
        try:
            reject_symlink_path(self.path)
        except WorkflowError:
            raise InvalidPayload() from None
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _auth(self):
        if self.scenario == "token_expired":
            raise TokenExpired()

    def _write(self, kind, payload, operation_id, media_id=None):
        operation_id = _identifier(operation_id)
        payload = _validated(payload)
        if media_id is not None:
            media_id = _identifier(media_id)
        hashed = hashlib.sha256(canonical({"payload": payload, "media_id": media_id}).encode()).hexdigest()
        self._auth()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM mock_operations WHERE operation_id=?",
                             (operation_id,)).fetchone()
            if old is not None:
                if old["kind"] != kind or old["payload_hash"] != hashed:
                    raise IdempotencyConflict()
                if old["state"] == "unknown":
                    raise ResultUnknown()
                return json.loads(old["receipt"])
            if self.scenario == "failure":
                raise UploadFailure()
            if kind == "update" and db.execute(
                "SELECT 1 FROM mock_drafts WHERE media_id=?", (media_id,)
            ).fetchone() is None:
                raise DraftNotFound()
            if self.scenario == "unknown_before_commit":
                db.execute("INSERT INTO mock_operations VALUES(?,?,?,'unknown',NULL)",
                           (operation_id, kind, hashed))
                db.commit()
                raise ResultUnknown()
            suffix = hashlib.sha256(operation_id.encode()).hexdigest()[:32]
            if kind == "media":
                receipt = {"media_id": "mock-media-" + suffix, "url": "mock-media://" + suffix,
                           "status": "media_uploaded", "simulation": True}
                db.execute("INSERT INTO mock_media VALUES(?,?)",
                           (receipt["media_id"], canonical(receipt)))
            else:
                receipt = {"media_id": media_id or "mock-draft-" + suffix,
                           "status": "draft_uploaded", "simulation": True}
                db.execute("INSERT INTO mock_drafts VALUES(?,?,?) ON CONFLICT(media_id) DO "
                           "UPDATE SET payload=excluded.payload, receipt=excluded.receipt",
                           (receipt["media_id"], canonical(payload), canonical(receipt)))
            db.execute("INSERT INTO mock_operations VALUES(?,?,?,'committed',?)",
                       (operation_id, kind, hashed, canonical(receipt)))
        if self.scenario == "unknown_after_commit":
            raise ResultUnknown()
        return receipt

    def upload_media(self, asset: dict, operation_id: str) -> dict:
        return self._write("media", asset, operation_id)

    def create_draft(self, payload: dict, operation_id: str) -> dict:
        return self._write("create", payload, operation_id)

    def update_draft(self, media_id: str, payload: dict, operation_id: str) -> dict:
        return self._write("update", payload, operation_id, media_id)

    def find_operation(self, operation_id: str) -> dict:
        operation_id = _identifier(operation_id)
        self._auth()
        with self._connect() as db:
            row = db.execute("SELECT state,receipt FROM mock_operations WHERE operation_id=?",
                             (operation_id,)).fetchone()
        if row is None:
            return {"status": "absent"}
        if row["state"] != "committed":
            return {"status": "unknown"}
        return {"status": "found", "receipt": json.loads(row["receipt"])}

    def get_draft(self, media_id: str) -> dict:
        media_id = _identifier(media_id)
        self._auth()
        with self._connect() as db:
            row = db.execute("SELECT payload,receipt FROM mock_drafts WHERE media_id=?",
                             (media_id,)).fetchone()
        if row is None:
            raise DraftNotFound()
        return {**json.loads(row["receipt"]), "payload": json.loads(row["payload"])}

    def verify_media_receipt(self, operation_id, receipt):
        """A shaped response alone cannot prove the local mock accepted media."""
        operation_id = _identifier(operation_id)
        self._auth()
        with self._connect() as db:
            operation = db.execute("SELECT kind,state,receipt FROM mock_operations "
                                   "WHERE operation_id=?", (operation_id,)).fetchone()
            media = db.execute("SELECT receipt FROM mock_media WHERE media_id=?",
                               (receipt.get("media_id"),)).fetchone()
        return bool(operation and media and operation["kind"] == "media"
                    and operation["state"] == "committed"
                    and canonical(json.loads(operation["receipt"])) == canonical(receipt)
                    and canonical(json.loads(media["receipt"])) == canonical(receipt))


def make_adapter(mode="mock", path="state/wechat-mock.sqlite3", *, scenario="success"):
    """Fail closed until specific account permissions and live access are confirmed."""
    if mode != "mock":
        raise CapabilityUnconfirmed()
    return MockWechatAdapter(path, scenario=scenario)
