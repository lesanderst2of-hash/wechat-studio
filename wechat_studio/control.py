"""Loopback-only control panel for Just One discovery; no publishing or scheduler."""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .adapter import AdapterError, InvalidPayload
from .control_page import CSS, HTML, JS
from .credentials import CredentialFileRejected, FileCredentialProvider, connect_account
from .justone_sources.justone import JustOneClient, SOURCES, _redact, _unique_object, search_plan
from .safety import WorkflowError, atomic_json, load_json
from .wechat_connection import CAPABILITIES, connection_profile
from .wechat_tokens import InvalidCredentials

MAX_BODY = 16_384
PANEL_VERSION = "WeChatControl/1"

_CONFIRMATIONS = ("account_permissions_confirmed", "api_contract_confirmed",
                  "network_access_confirmed", "credential_access_confirmed")
_BLOCKER_ALIASES = {"wechat_credential_account_mismatch": "fingerprint_mismatch"}
_UNSET = object()

_DEFAULT_ERROR_CODES = {400: "invalid_request", 403: "forbidden", 404: "not_found",
                        409: "conflict", 413: "payload_too_large",
                        415: "unsupported_media_type", 429: "rate_limited",
                        500: "internal_error"}


class ControlError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        self.status = status
        self.code = code or _DEFAULT_ERROR_CODES.get(status, "request_failed")
        super().__init__(message)


def options(data: Any, *, live: bool = False) -> dict[str, Any]:
    allowed = {"keyword", "sources", "sort", "period"}
    if live:
        allowed |= {"token", "confirm_billable", "request_id"}
    if not isinstance(data, dict) or set(data) - allowed:
        raise ControlError(400, "请求字段不正确。", "invalid_fields")
    keyword = data.get("keyword", "")
    sources = data.get("sources", list(SOURCES))
    sort, period = data.get("sort", "relevance"), data.get("period", "week")
    if (not isinstance(keyword, str) or not isinstance(sources, list)
            or not 1 <= len(sources) <= 3 or any(not isinstance(s, str) for s in sources)
            or not isinstance(sort, str) or not isinstance(period, str)
            or any(ord(c) < 32 for c in keyword)):
        raise ControlError(400, "请填写有效关键词并选择 1–3 个平台。", "invalid_fields")
    try:
        search_plan(keyword, tuple(sources), sort, period)
    except ValueError:
        raise ControlError(400, "关键词、平台、排序或时间范围无效。", "invalid_search_options") from None
    return {"keyword": keyword.strip(), "sources": tuple(dict.fromkeys(sources)),
            "sort": sort, "period": period}


class ControlApp:
    """State belongs to this process. Refreshes and credential changes never reset it."""
    def __init__(self, *, allow_live: bool = False, max_requests: int = 3,
                 connection_profile_value: Any = _UNSET, credentials_file: str | None = None,
                 connection_path: str | None = None):
        if type(max_requests) is not int or not 1 <= max_requests <= 100:
            raise ValueError("max_requests must be an integer between 1 and 100")
        self.allow_live = allow_live is True
        self.limit = max_requests
        self.used = 0
        self.busy = False
        self.key = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.attempts: dict[str, dict[str, Any]] = {}
        self.last_report: dict[str, Any] | None = None
        # Account-side wiring is operator-supplied at process startup only;
        # nothing here is ever accepted from the browser. The declaration
        # path is likewise fixed at startup: the panel may edit the file's
        # contents, but the browser never supplies or chooses the path.
        self._connection_profile_value = connection_profile_value
        self._credentials_file = credentials_file
        self._connection_path = connection_path

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {"live_enabled": self.allow_live, "limit": self.limit,
                    "reserved": self.used, "remaining": self.limit - self.used,
                    "busy": self.busy,
                    "environment_token_configured": bool(os.environ.get("JUSTONEAPI_TOKEN", "").strip())
                    if self.allow_live else False,
                    "last_report": copy.deepcopy(self.last_report),
                    "scope": "process_only", "publishing_enabled": False}

    def account_status(self) -> dict[str, Any]:
        """Read-only WeChat account wiring status; no network, no state writes.

        Only non-secret facts leave this method: fingerprints are SHA-256
        digests, and provider failures collapse to stable codes. Credential
        values, file contents, and exception text are never included.
        """
        result: dict[str, Any] = {
            "configured": False, "status": "not_configured", "provider": None,
            "account_fingerprint": None, "provider_account_fingerprint": None,
            "fingerprint_match": False, "credentials_read": False,
            "confirmations": {key: False for key in _CONFIRMATIONS},
            "capabilities": {key: False for key in CAPABILITIES},
            "blockers": [], "runtime_enabled": False, "ready_for_real_drafts": False,
            "network_calls": 0, "state_mutations": 0,
            "guidance": "启动控制台时同时添加 --connection <声明JSON> 与 "
                        "--credentials-file <凭据JSON> 后，这里会显示账号连接状态。",
        }
        if self._connection_profile_value is _UNSET and self._credentials_file is None:
            return result
        if self._connection_profile_value is _UNSET or self._credentials_file is None:
            result.update(status="configuration_incomplete",
                          guidance="账号接入需要同时提供 --connection 与 "
                                   "--credentials-file；当前只提供了一项。")
            return result
        result.update(configured=True, provider="file",
                      guidance="状态由本机凭据文件与连接声明实时核对；不联网，不启用真实草稿。")
        try:
            profile = connection_profile(self._connection_profile_value)
        except AdapterError:
            result.update(status="profile_invalid", blockers=["profile_invalid"])
            return result
        result["account_fingerprint"] = profile["account_fingerprint"]
        result["confirmations"] = {key: profile[key] for key in _CONFIRMATIONS}
        result["capabilities"] = dict(profile["capabilities"])
        provider = FileCredentialProvider(self._credentials_file)
        try:
            check = connect_account(self._connection_profile_value, provider,
                                    provider_kind="file")
        except (CredentialFileRejected, InvalidCredentials):
            result.update(status="credential_file_rejected",
                          blockers=["credential_file_rejected"])
            return result
        except InvalidPayload:
            result.update(status="profile_invalid", blockers=["profile_invalid"])
            return result
        except AdapterError as error:
            code = _BLOCKER_ALIASES.get(error.code, error.code)
            result.update(status=code, blockers=[code])
            return result
        except Exception:
            result.update(status="account_check_failed", blockers=["account_check_failed"])
            return result
        result.update(
            provider_account_fingerprint=check["provider_account_fingerprint"],
            fingerprint_match=check["fingerprint_match"],
            credentials_read=check["credentials_read"],
            blockers=[_BLOCKER_ALIASES.get(b, b) for b in check["blockers"]])
        if check["fingerprint_match"]:
            result["status"] = "ok"
        elif check["credentials_read"]:
            result["status"] = "fingerprint_mismatch"
        else:
            result["status"] = "account_identity_unconfirmed"
        return result

    def account_profile(self) -> dict[str, Any]:
        """Current connection declaration, sanitized for in-panel editing.

        The stored value passes through connection_profile(), so only schema
        fields survive and secret-like material can never be served (the
        connection layer screens it out before validation). Mirroring
        /api/account/status, an unconfigured panel is reported in the body
        with HTTP 200 rather than as a transport error.
        """
        if self._connection_profile_value is _UNSET:
            return {"ok": False, "error": {
                "code": "profile_not_configured",
                "message": "启动控制台时未提供 --connection 连接声明，页面无法编辑声明。"}}
        try:
            profile = connection_profile(self._connection_profile_value)
        except (AdapterError, WorkflowError):
            return {"ok": False, "error": {
                "code": "profile_invalid",
                "message": "当前连接声明无效，无法在页面编辑；请修正启动时提供的声明文件。"}}
        return {"ok": True, "configured": True,
                "editable": self._connection_path is not None,
                "profile": profile}

    def save_account_profile(self, data: Any) -> dict[str, Any]:
        """Validate an edited declaration, persist it, return fresh status.

        The write target is only ever the path supplied at process startup
        via --connection; the browser never supplies or chooses a path.
        Validation is the connection layer's own schema: unknown fields,
        secret-bearing keys, and wrong types are all rejected before any
        write, and the file is replaced atomically.
        """
        if self._connection_path is None:
            raise ControlError(400, "未配置连接声明：启动控制台时未提供 --connection，"
                                    "页面无法保存声明。", "profile_not_configured")
        try:
            profile = connection_profile(data)
        except WorkflowError as error:
            if str(error) == "credential_like_input":
                raise ControlError(400, "连接声明不能包含密钥类字段；AppSecret 不经过浏览器，"
                                        "也不能写进声明。未保存任何修改。",
                                   "profile_secret_rejected") from None
            raise ControlError(400, "连接声明无效，未保存任何修改。", "profile_invalid") from None
        except (AdapterError, ValueError):
            raise ControlError(400, "连接声明无效：字段、类型或取值不符合声明格式，"
                                    "未保存任何修改。", "profile_invalid") from None
        try:
            atomic_json(self._connection_path, profile)
        except Exception:
            raise ControlError(500, "连接声明保存失败；请检查声明文件是否可写。",
                               "profile_write_failed") from None
        with self.lock:
            self._connection_profile_value = profile
        return self.account_status()

    def account_check(self) -> dict[str, Any]:
        """Re-run the server-side connection check and return fresh status.

        The check is recomputed from the local declaration and credentials
        file on every call; it performs no network calls and writes nothing.
        """
        return self.account_status()

    def session(self) -> dict[str, Any]:
        """Compact process + account summary the page renders on load."""
        status = self.status()
        account = self.account_status()
        return {"ok": True, "panel_version": PANEL_VERSION,
                "mode": "live" if self.allow_live else "offline",
                "live_enabled": status["live_enabled"],
                "requests": {"limit": status["limit"], "reserved": status["reserved"],
                             "remaining": status["remaining"], "busy": status["busy"]},
                "environment_token_configured": status["environment_token_configured"],
                "publishing_enabled": False, "scope": status["scope"],
                "last_report": status["last_report"],
                "account": {"configured": account["configured"],
                            "status": account["status"],
                            "fingerprint_match": account["fingerprint_match"],
                            "credentials_read": account["credentials_read"],
                            "blockers": account["blockers"],
                            "runtime_enabled": False, "network_calls": 0}}

    def plan(self, data: Any) -> dict[str, Any]:
        opt = options(data)
        plans = search_plan(**opt)
        return {"mode": "dry_run", "ok": True, "requests_sent": 0,
                "planned_requests": len(plans), "requests": plans, "items": [],
                "notice": "只展示计划，未调用供应商；搜索摘要不是已核实证据。"}

    def search(self, data: Any) -> dict[str, Any]:
        opt = options(data, live=True)
        if not self.allow_live:
            raise ControlError(403, "服务端未开放真实检索；请使用 --allow-live 启动。", "live_not_enabled")
        if data.get("confirm_billable") is not True:
            raise ControlError(400, "必须确认本次请求可能消耗接口额度或余额。", "billable_not_confirmed")
        rid = data.get("request_id")
        if not isinstance(rid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,80}", rid):
            raise ControlError(400, "缺少有效的请求编号。", "invalid_request_id")
        token = data.get("token", "")
        if not isinstance(token, str) or len(token) > 4096:
            raise ControlError(400, "Token 格式不正确。", "invalid_token")
        token = token.strip() or os.environ.get("JUSTONEAPI_TOKEN", "").strip()
        if (not token or token.lower() in {"your_api_key", "your_token", "replace_me"}
                or len(token) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise ControlError(400, "请输入有效 Token，或配置服务端 JUSTONEAPI_TOKEN。", "invalid_token")
        # Keep only an HMAC, never the token, for per-process idempotency checks.
        # The signed material carries the token's SHA-256 digest, not the raw
        # token; a different credential still conflicts, exactly as before.
        token_digest = hashlib.sha256(token.encode()).hexdigest()
        signature = hmac.new(self.key.encode(),
                             (json.dumps(opt, sort_keys=True) + "\0" + token_digest).encode(),
                             hashlib.sha256).hexdigest()
        count = len(opt["sources"])
        with self.lock:
            previous = self.attempts.get(rid)
            if previous:
                if not hmac.compare_digest(previous["signature"], signature):
                    raise ControlError(409, "同一请求编号不能用于不同的参数或凭据。", "request_conflict")
                if previous["report"] is None:
                    raise ControlError(409, "该请求仍在运行；请刷新状态，不要重新提交。", "request_in_progress")
                return copy.deepcopy(previous["report"])
            if self.busy:
                raise ControlError(409, "已有检索正在运行；请先刷新状态。", "process_busy")
            if self.used + count > self.limit:
                raise ControlError(429, "本进程剩余请求次数不足；未发送本批请求。", "quota_exhausted")
            self.used += count
            self.busy = True
            self.attempts[rid] = {"signature": signature, "report": None}
        report: dict[str, Any] = {"mode": "live", "ok": False, "items": [],
                                  "error": "结果不明，请核对供应商控制台；不要自动重试。",
                                  "potentially_billable": True, "actual_cost": None}
        try:
            report = JustOneClient(token, allow_billable=True, max_requests=count).search(**opt)
            if not isinstance(report, dict):
                raise ValueError("invalid report")
        except Exception:
            # Never echo provider exception text, request URLs, or credentials.
            report = {"mode": "live", "ok": False, "items": [], "results": [],
                      "error": "检索异常，结果不明；已预留次数不退回，请先核对供应商控制台。",
                      "potentially_billable": True, "actual_cost": None}
        finally:
            report = _redact({**report, "request_id": rid,
                              "control_requests_reserved": count}, token)
            token = ""
            with self.lock:
                self.busy = False
                self.last_report = copy.deepcopy(report)
                self.attempts[rid]["report"] = copy.deepcopy(report)
        return report


class ControlServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, app: ControlApp):
        self.app = app
        super().__init__(("127.0.0.1", port), ControlHandler)

    def handle_error(self, request, client_address):
        pass  # Do not log payloads or exception locals containing a transient token.


class ControlHandler(BaseHTTPRequestHandler):
    server_version = PANEL_VERSION
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format, *args):
        pass  # No access log: URLs, headers and request bodies must not leak credentials.

    def send_error(self, code, message=None, explain=None):
        self.fail(code, "request_rejected", "请求被拒绝。")

    def fail(self, status: int, code: str, message: str):
        self.respond(status, {"ok": False, "error": {"code": code, "message": message}})

    def respond(self, code: int, value: Any, content_type="application/json; charset=utf-8"):
        body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode() if isinstance(value, dict) else value.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def guard(self, *, api=False, write=False):
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host", "")
        for name in ("Host", "Origin", "X-Control-Key", "Content-Length", "Content-Type"):
            if len(self.headers.get_all(name, [])) > 1:
                raise ControlError(400, "重复的请求头。", "duplicate_headers")
        if host not in hosts or self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
            raise ControlError(403, "只允许本机同源访问。", "local_only")
        origin = self.headers.get("Origin")
        if (origin is not None or write) and origin != "http://" + host:
            raise ControlError(403, "来源校验失败。", "origin_rejected")
        if api and not hmac.compare_digest(self.headers.get("X-Control-Key", ""), self.server.app.key):
            raise ControlError(403, "页面会话失效，请重新打开控制台。", "session_invalid")

    def do_GET(self):
        try:
            self.guard(api=self.path.startswith("/api/"))
            if self.path == "/":
                self.respond(200, HTML.replace("__CONTROL_KEY__", self.server.app.key), "text/html; charset=utf-8")
            elif self.path == "/app.css":
                self.respond(200, CSS, "text/css; charset=utf-8")
            elif self.path == "/app.js":
                self.respond(200, JS, "text/javascript; charset=utf-8")
            elif self.path == "/api/status":
                self.respond(200, self.server.app.status())
            elif self.path == "/api/session":
                self.respond(200, self.server.app.session())
            elif self.path == "/api/account/status":
                self.respond(200, self.server.app.account_status())
            elif self.path == "/api/account/profile":
                self.respond(200, self.server.app.account_profile())
            else:
                self.fail(404, "not_found", "页面不存在。")
        except ControlError as error:
            self.fail(error.status, error.code, str(error))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.fail(500, "internal_error", "内部异常；请刷新状态并核对最近结果，勿直接重试。")

    def do_POST(self):
        try:
            self.guard(api=True, write=True)
            if self.path not in ("/api/plan", "/api/search",
                                 "/api/account/profile", "/api/account/check"):
                raise ControlError(404, "接口不存在。", "route_not_found")
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding"):
                raise ControlError(400, "不支持该请求编码。", "unsupported_encoding")
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ControlError(415, "仅接受 JSON。", "json_required")
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdigit() or not 1 <= int(length) <= MAX_BODY:
                raise ControlError(413, "请求体为空或过大。", "body_size")
            data = json.loads(self.rfile.read(int(length)), object_pairs_hook=_unique_object,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            app = self.server.app
            if self.path == "/api/plan":
                result = app.plan(data)
            elif self.path == "/api/search":
                result = app.search(data)
            elif self.path == "/api/account/profile":
                result = app.save_account_profile(data)
            else:  # /api/account/check takes no meaningful payload.
                if not isinstance(data, dict):
                    raise ControlError(400, "请求字段不正确。", "invalid_fields")
                result = app.account_check()
            self.respond(200, result)
        except ControlError as error:
            self.fail(error.status, error.code, str(error))
        except (ValueError, UnicodeError, RecursionError, TimeoutError):
            self.fail(400, "invalid_json", "无法读取有效 JSON 请求。")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.fail(500, "internal_error", "内部异常；请刷新状态并核对最近结果，勿直接重试。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="公众号素材控制台，仅监听本机；默认不开放真实调用。")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--allow-live", action="store_true", help="允许界面经逐次确认后调用 Just One API")
    parser.add_argument("--max-requests", type=int, default=3, help="整个服务进程的请求次数上限；不是金额预算")
    parser.add_argument("--connection", help="非敏感微信连接声明 JSON；与 --credentials-file 同时提供后，面板显示账号连接状态，声明可在面板内编辑并写回该文件")
    parser.add_argument("--credentials-file", help="仓库与状态目录之外的本机凭据 JSON（权限须为 0600）；只在本机读取，绝不经过浏览器")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    profile_value: Any = _UNSET
    if args.connection:
        try:
            profile_value = load_json(args.connection)
        except Exception:
            print("启动失败：连接声明文件无法读取，或包含不允许出现的密钥类字段。")
            return 2
    try:
        app = ControlApp(allow_live=args.allow_live, max_requests=args.max_requests,
                         connection_profile_value=profile_value,
                         credentials_file=args.credentials_file,
                         connection_path=args.connection)
        server = ControlServer(args.port, app)
    except (ValueError, OSError):
        print("启动失败：检查端口是否占用，以及请求上限是否在 1–100。")
        return 2
    print(f"控制台：http://127.0.0.1:{args.port}（仅本机，Ctrl+C 停止）", flush=True)
    print(f"真实调用：{'经确认后允许' if app.allow_live else '关闭'}；本进程上限 {app.limit} 次。", flush=True)
    configured = profile_value is not _UNSET and args.credentials_file
    print(f"账号状态：{'已接入声明与凭据文件，面板可编辑声明、只读凭据' if configured else '未配置（不影响素材检索）'}。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("控制台已停止；已发出的请求可能仍消耗额度，请核对供应商控制台。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
