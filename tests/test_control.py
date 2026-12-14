"""Control-panel tests. Provider calls are synthetic; only loopback HTTP is allowed."""
import hashlib
import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from wechat_studio.control import (ControlApp, ControlError, ControlServer, MAX_BODY,
                                   PANEL_VERSION)
from wechat_studio.control import main as control_main
from wechat_studio.control_page import HTML, JS
from wechat_studio.justone_sources.justone import HttpResponse

TOKEN = "synthetic-private-token-NOT-REAL"
OPTIONS = {"keyword": "人工智能", "sources": ["wechat", "zhihu", "xiaohongshu"],
           "sort": "latest", "period": "week"}
ACCOUNT_APP_ID = "wx-synthetic-app-id"
ACCOUNT_SECRET = "synthetic-account-secret-NOT-REAL"


def account_fingerprint(app_id=ACCOUNT_APP_ID):
    return "wechat-account-" + hashlib.sha256(app_id.encode("utf-8")).hexdigest()


def account_profile(**changes):
    profile = {"account_fingerprint": account_fingerprint(),
               "account_permissions_confirmed": True,
               "credential_access_confirmed": True,
               "capabilities": {"stable_token": True, "cover_upload": False,
                                "inline_upload": False, "draft_create": True,
                                "draft_update": False, "draft_read": False,
                                "draft_list": False}}
    profile.update(changes)
    return profile


def credentials_file(testcase, mode=0o600):
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    path = os.path.join(tmp.name, "credentials.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"app_id": ACCOUNT_APP_ID, "app_secret": ACCOUNT_SECRET}, handle)
    os.chmod(path, mode)
    return path


def profile_file(testcase, **changes):
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    path = os.path.join(tmp.name, "connection.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(account_profile(**changes), handle)
    return path


def payload(**changes):
    return {**OPTIONS, "token": TOKEN, "confirm_billable": True,
            "request_id": "request-000000000001", **changes}


def synthetic(request, timeout):
    params = parse_qs(request.data.decode() if request.data else urlsplit(request.full_url).query)
    assert params["token"] == [TOKEN]
    data = {"code": 0, "data": {"items": [{"id": "one", "title": "合成测试 " + TOKEN,
              "url": "https://www.zhihu.com/question/1", "excerpt": "未核查的合成摘要"}]}}
    return HttpResponse(200, json.dumps(data).encode())


class ProviderGuard(unittest.TestCase):
    def setUp(self):
        transport = patch("wechat_studio.justone_sources.justone._http", side_effect=synthetic)
        self.transport = transport.start()
        self.addCleanup(transport.stop)
        connect, resolve = socket.socket.connect, socket.getaddrinfo
        def local_connect(sock, address):
            if not isinstance(address, tuple) or address[0] != "127.0.0.1":
                raise AssertionError("external network forbidden")
            return connect(sock, address)
        def local_resolve(host, *args, **kwargs):
            if host != "127.0.0.1":
                raise AssertionError("external DNS forbidden")
            return resolve(host, *args, **kwargs)
        for name, effect in (("socket.socket.connect", local_connect),
                             ("socket.getaddrinfo", local_resolve)):
            guard = patch(name, side_effect=effect) if name.endswith("getaddrinfo") else patch(name, effect)
            guard.start()
            self.addCleanup(guard.stop)


class AppTests(ProviderGuard):
    def test_default_is_offline_and_plan_uses_existing_contract(self):
        app = ControlApp()
        plan = app.plan(OPTIONS)
        self.assertEqual(plan["requests_sent"], 0)
        self.assertEqual([r["method"] for r in plan["requests"]], ["POST", "GET", "GET"])
        with self.assertRaises(ControlError):
            app.search(payload())
        self.transport.assert_not_called()

    def test_live_integrates_real_adapter_with_synthetic_transport(self):
        app = ControlApp(allow_live=True)
        result = app.search(payload())
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["items"]), 3)
        self.assertEqual(self.transport.call_count, 3)
        self.assertEqual(app.status()["remaining"], 0)
        self.assertTrue(all(i["verified"] is False for i in result["items"]))

    def test_token_not_stored_or_returned(self):
        app = ControlApp(allow_live=True)
        app.search(payload())
        self.assertNotIn(TOKEN, json.dumps(app.status()))
        self.assertNotIn(TOKEN, json.dumps(app.attempts))
        self.assertNotIn(TOKEN, repr(app.__dict__))

    def test_confirmation_and_real_boolean_required(self):
        for value in (False, "true", 1, None):
            with self.subTest(value=value), self.assertRaises(ControlError):
                ControlApp(allow_live=True).search(payload(confirm_billable=value))
        self.transport.assert_not_called()

    def test_invalid_or_missing_token_sends_nothing(self):
        with patch.dict(os.environ, {}, clear=True):
            for value in ("", "YOUR_TOKEN", "x\ny", "x" * 4097, {}, "中文"):
                with self.subTest(value=str(value)[:20]), self.assertRaises(ControlError):
                    ControlApp(allow_live=True).search(payload(token=value))
        self.transport.assert_not_called()

    def test_environment_token_supported_without_exposure(self):
        with patch.dict(os.environ, {"JUSTONEAPI_TOKEN": TOKEN}):
            app = ControlApp(allow_live=True)
            self.assertTrue(app.status()["environment_token_configured"])
            self.assertTrue(app.search(payload(token=""))["ok"])
            self.assertNotIn(TOKEN, json.dumps(app.status()))

    def test_batch_budget_checked_before_any_call(self):
        app = ControlApp(allow_live=True, max_requests=2)
        with self.assertRaises(ControlError) as error:
            app.search(payload())
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(app.status()["reserved"], 0)
        self.transport.assert_not_called()

    def test_repeated_request_returns_cached_result_without_spend(self):
        app = ControlApp(allow_live=True)
        first = app.search(payload())
        second = app.search(payload())
        self.assertEqual(first, second)
        self.assertEqual(self.transport.call_count, 3)
        self.assertEqual(app.status()["reserved"], 3)

    def test_conflicting_request_id_is_rejected(self):
        app = ControlApp(allow_live=True, max_requests=6)
        app.search(payload())
        with self.assertRaises(ControlError) as error:
            app.search(payload(keyword="不同关键词"))
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.transport.call_count, 3)

    def test_different_token_still_conflicts_for_same_request_id(self):
        # Control deliberately binds a request id to its credential. The signed
        # material now carries only the token's SHA-256 digest instead of the
        # raw token, but a retry presenting a different token is still a
        # conflict and spends nothing.
        app = ControlApp(allow_live=True, max_requests=6)
        app.search(payload())
        with self.assertRaises(ControlError) as error:
            app.search(payload(token=TOKEN + "-rotated"))
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.transport.call_count, 3)

    def test_refresh_and_new_request_cannot_reset_budget(self):
        app = ControlApp(allow_live=True)
        app.search(payload())
        for _ in range(5):
            self.assertEqual(app.status()["remaining"], 0)
        with self.assertRaises(ControlError):
            app.search(payload(request_id="request-000000000002"))
        self.assertEqual(self.transport.call_count, 3)

    def test_concurrent_batch_is_rejected(self):
        entered, finish = threading.Event(), threading.Event()
        def slow(request, timeout):
            entered.set()
            finish.wait(5)
            return synthetic(request, timeout)
        self.transport.side_effect = slow
        app = ControlApp(allow_live=True, max_requests=6)
        worker = threading.Thread(target=lambda: app.search(payload()))
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertTrue(app.status()["busy"])
            for rid in ("request-000000000001", "request-000000000002"):
                with self.assertRaises(ControlError) as error:
                    app.search(payload(request_id=rid))
                self.assertEqual(error.exception.status, 409)
        finally:
            finish.set()
            worker.join(5)
        self.assertFalse(app.status()["busy"])

    def test_partial_failure_keeps_other_platforms_and_no_retry(self):
        def mixed(request, timeout):
            if "/zhihu/" in request.full_url:
                return HttpResponse(200, b'{"code":601}')
            return synthetic(request, timeout)
        self.transport.side_effect = mixed
        app = ControlApp(allow_live=True)
        result = app.search(payload())
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(self.transport.call_count, 3)
        self.assertEqual(app.status()["remaining"], 0)

    def test_unexpected_failure_is_redacted_and_not_refunded(self):
        app = ControlApp(allow_live=True)
        with patch("wechat_studio.control.JustOneClient", side_effect=RuntimeError(TOKEN)):
            result = app.search(payload())
        self.assertFalse(result["ok"])
        self.assertNotIn(TOKEN, json.dumps(result))
        self.assertEqual(app.status()["remaining"], 0)
        self.assertFalse(app.status()["busy"])

    def test_invalid_fields_and_types_rejected(self):
        invalid = [[], {**OPTIONS, "unknown": 1}, {**OPTIONS, "token": TOKEN},
                   {**OPTIONS, "keyword": "\n"}, {**OPTIONS, "sources": []},
                   {**OPTIONS, "sources": ["bad"]}, {**OPTIONS, "sources": "wechat"},
                   {**OPTIONS, "sort": []}, {**OPTIONS, "period": None}]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ControlError):
                ControlApp().plan(value)
        self.transport.assert_not_called()

    def test_invalid_process_limit_rejected(self):
        for value in (0, 101, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ControlApp(max_requests=value)

    def test_duplicate_platforms_charged_once(self):
        app = ControlApp(allow_live=True, max_requests=1)
        result = app.search(payload(sources=["zhihu", "zhihu"]))
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(self.transport.call_count, 1)

    def test_status_copy_cannot_mutate_cached_results(self):
        app = ControlApp(allow_live=True)
        app.search(payload())
        app.status()["last_report"]["items"].clear()
        self.assertEqual(len(app.status()["last_report"]["items"]), 3)

    def test_assets_have_no_external_scripts_or_persistence(self):
        self.assertNotIn("https://", HTML)
        for forbidden in ("innerHTML", "localStorage", "sessionStorage", "document.cookie", "eval("):
            self.assertNotIn(forbidden, JS)
        self.assertIn("textContent", JS)
        self.assertIn("noopener noreferrer", JS)

    def test_page_wires_session_and_account_panels(self):
        for needle in ('id="session-pill"', 'id="account"', 'id="account-refresh"',
                       'id="account-blockers"', 'id="account-fingerprint"',
                       "账号状态", "AppSecret 不经过浏览器", 'aria-live="polite"'):
            self.assertIn(needle, HTML)
        for needle in ("/api/session", "/api/account/status", "aria-busy",
                       "renderAccount", "fingerprint_mismatch", "blockerHints"):
            self.assertIn(needle, JS)

    def test_page_wires_account_profile_editing(self):
        for needle in ('id="profile-form"', 'id="profile-fingerprint"',
                       'id="profile-note"', 'id="account-save"', 'id="account-check"',
                       'name="pconf"', 'name="pcap"', "保存声明", "连接核对",
                       "不能修改凭据内容", "也不能选择文件路径"):
            self.assertIn(needle, HTML)
        for needle in ("/api/account/profile", "/api/account/check",
                       "loadProfile", "profilePayload", "setProfileEditable"):
            self.assertIn(needle, JS)


class AccountTests(ProviderGuard):
    def configured_app(self, **profile_changes):
        return ControlApp(connection_profile_value=account_profile(**profile_changes),
                          credentials_file=credentials_file(self))

    def test_account_unconfigured_by_default(self):
        status = ControlApp().account_status()
        self.assertFalse(status["configured"])
        self.assertEqual(status["status"], "not_configured")
        self.assertEqual(status["network_calls"], 0)
        self.assertEqual(status["state_mutations"], 0)
        self.assertFalse(status["runtime_enabled"])

    def test_account_match_reports_only_non_secret_facts(self):
        status = self.configured_app().account_status()
        self.assertEqual(status["status"], "ok")
        self.assertTrue(status["fingerprint_match"])
        self.assertTrue(status["credentials_read"])
        self.assertEqual(status["account_fingerprint"], account_fingerprint())
        self.assertTrue(status["capabilities"]["draft_create"])
        self.assertFalse(status["capabilities"]["draft_read"])
        self.assertTrue(status["confirmations"]["account_permissions_confirmed"])
        self.assertFalse(status["confirmations"]["api_contract_confirmed"])
        self.assertNotIn(ACCOUNT_SECRET, json.dumps(status))
        self.assertNotIn(ACCOUNT_APP_ID, json.dumps(status))

    def test_account_fingerprint_mismatch(self):
        app = self.configured_app(
            account_fingerprint=account_fingerprint("wx-other-app-id"))
        status = app.account_status()
        self.assertEqual(status["status"], "fingerprint_mismatch")
        self.assertTrue(status["credentials_read"])
        self.assertFalse(status["fingerprint_match"])
        self.assertIn("fingerprint_mismatch", status["blockers"])
        self.assertNotIn(ACCOUNT_SECRET, json.dumps(status))

    def test_account_credentials_file_rejected(self):
        app = ControlApp(connection_profile_value=account_profile(),
                         credentials_file=credentials_file(self, mode=0o644))
        status = app.account_status()
        self.assertEqual(status["status"], "credential_file_rejected")
        self.assertFalse(status["credentials_read"])
        self.assertNotIn(ACCOUNT_SECRET, json.dumps(status))

    def test_account_configuration_incomplete(self):
        only_file = ControlApp(credentials_file=credentials_file(self))
        self.assertEqual(only_file.account_status()["status"], "configuration_incomplete")
        only_profile = ControlApp(connection_profile_value=account_profile())
        self.assertEqual(only_profile.account_status()["status"], "configuration_incomplete")

    def test_account_profile_invalid(self):
        app = ControlApp(connection_profile_value={"account_fingerprint": "not-a-fingerprint"},
                         credentials_file=credentials_file(self))
        status = app.account_status()
        self.assertEqual(status["status"], "profile_invalid")
        self.assertFalse(status["credentials_read"])

    def test_account_identity_unconfirmed_does_not_read_credentials(self):
        app = ControlApp(connection_profile_value={}, credentials_file=credentials_file(self))
        status = app.account_status()
        self.assertEqual(status["status"], "account_identity_unconfirmed")
        self.assertTrue(status["configured"])
        self.assertFalse(status["credentials_read"])

    def test_session_summarizes_process_and_account(self):
        session = self.configured_app().session()
        self.assertTrue(session["ok"])
        self.assertEqual(session["panel_version"], PANEL_VERSION)
        self.assertEqual(session["mode"], "offline")
        self.assertEqual(session["requests"]["remaining"], 3)
        self.assertTrue(session["account"]["configured"])
        self.assertTrue(session["account"]["fingerprint_match"])
        self.assertEqual(session["account"]["network_calls"], 0)
        self.assertNotIn(ACCOUNT_SECRET, json.dumps(session))
        self.assertNotIn(ACCOUNT_APP_ID, json.dumps(session))

    def test_session_requests_reflect_reservations(self):
        app = ControlApp(allow_live=True)
        app.search(payload())
        session = app.session()
        self.assertEqual(session["mode"], "live")
        self.assertEqual(session["requests"]["reserved"], 3)
        self.assertEqual(session["requests"]["remaining"], 0)

    def test_main_rejects_unreadable_connection_file(self):
        self.assertEqual(control_main(["--connection", "/nonexistent/profile.json",
                                       "--credentials-file", "/nonexistent/creds.json"]), 2)


class AccountProfileEditTests(ProviderGuard):
    def editable_app(self, **changes):
        path = profile_file(self, **changes)
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        app = ControlApp(connection_profile_value=value,
                         credentials_file=credentials_file(self),
                         connection_path=path)
        return app, path

    def test_profile_get_serves_sanitized_declaration(self):
        app, _ = self.editable_app()
        result = app.account_profile()
        self.assertTrue(result["ok"])
        self.assertTrue(result["editable"])
        profile = result["profile"]
        self.assertEqual(profile["version"], "wechat-draft-connection-v1")
        self.assertEqual(profile["account_fingerprint"], account_fingerprint())
        self.assertEqual(set(profile["capabilities"]),
                         {"stable_token", "cover_upload", "inline_upload", "draft_create",
                          "draft_update", "draft_read", "draft_list"})
        self.assertEqual(profile["max_write_attempts"], 3)
        self.assertNotIn(ACCOUNT_SECRET, json.dumps(result))
        self.assertNotIn(ACCOUNT_APP_ID, json.dumps(result))

    def test_profile_get_with_secret_like_value_never_serves_it(self):
        app = ControlApp(connection_profile_value={**account_profile(),
                                                   "app_secret": ACCOUNT_SECRET},
                         credentials_file=credentials_file(self),
                         connection_path=profile_file(self))
        result = app.account_profile()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "profile_invalid")
        self.assertNotIn(ACCOUNT_SECRET, json.dumps(result))

    def test_profile_get_unconfigured(self):
        result = ControlApp().account_profile()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "profile_not_configured")

    def test_profile_save_happy_path_updates_file_and_status(self):
        app, path = self.editable_app()
        edited = app.account_profile()["profile"]
        edited["api_contract_confirmed"] = True
        edited["capabilities"]["draft_read"] = True
        status = app.save_account_profile(edited)
        self.assertEqual(status["status"], "ok")
        self.assertTrue(status["fingerprint_match"])
        self.assertTrue(status["confirmations"]["api_contract_confirmed"])
        self.assertTrue(status["capabilities"]["draft_read"])
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertTrue(saved["api_contract_confirmed"])
        self.assertTrue(saved["capabilities"]["draft_read"])
        self.assertEqual(saved["account_fingerprint"], account_fingerprint())
        # Atomic replace leaves no temporary files behind.
        self.assertEqual(os.listdir(os.path.dirname(path)), ["connection.json"])
        self.assertEqual(app.account_profile()["profile"]["api_contract_confirmed"], True)

    def test_profile_save_rejected_without_startup_path(self):
        for app in (ControlApp(),
                    ControlApp(connection_profile_value=account_profile(),
                               credentials_file=credentials_file(self))):
            with self.assertRaises(ControlError) as error:
                app.save_account_profile(account_profile())
            self.assertEqual(error.exception.code, "profile_not_configured")
            self.assertEqual(error.exception.status, 400)

    def test_profile_save_rejects_secret_bearing_payload(self):
        app, path = self.editable_app()
        before = Path(path).read_bytes()
        with self.assertRaises(ControlError) as error:
            app.save_account_profile({**account_profile(), "app_secret": ACCOUNT_SECRET})
        self.assertEqual(error.exception.code, "profile_secret_rejected")
        self.assertEqual(Path(path).read_bytes(), before)

    def test_profile_save_rejects_schema_violations(self):
        app, path = self.editable_app()
        before = Path(path).read_bytes()
        bad_payloads = (
            {**account_profile(), "unknown_field": True},
            {**account_profile(), "api_contract_confirmed": "yes"},
            {**account_profile(), "account_fingerprint": "not-a-fingerprint"},
            {**account_profile(), "max_write_attempts": 99},
            {**account_profile(), "capabilities": {"draft_create": True}},
            ["not", "a", "dict"],
        )
        for bad in bad_payloads:
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(ControlError) as error:
                    app.save_account_profile(bad)
                self.assertEqual(error.exception.code, "profile_invalid")
        self.assertEqual(Path(path).read_bytes(), before)

    def test_account_check_returns_status_and_writes_nothing(self):
        app, path = self.editable_app()
        before = Path(path).read_bytes()
        status = app.account_check()
        self.assertEqual(status["status"], "ok")
        self.assertTrue(status["fingerprint_match"])
        self.assertEqual(status["network_calls"], 0)
        self.assertEqual(status["state_mutations"], 0)
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertEqual(os.listdir(os.path.dirname(path)), ["connection.json"])


class HTTPTests(ProviderGuard):
    def setUp(self):
        super().setUp()
        self.app = ControlApp(allow_live=True)
        self.server = ControlServer(0, self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def request(self, method="GET", path="/api/status", body=None, headers=None):
        hdr = {"X-Control-Key": self.app.key, "Origin": f"http://127.0.0.1:{self.port}"}
        if body is not None:
            hdr["Content-Type"] = "application/json"
        if headers:
            hdr.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=hdr)
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read().decode()
        finally:
            conn.close()

    def test_page_and_assets_served_with_security_headers(self):
        for path in ("/", "/app.js", "/app.css"):
            code, headers, body = self.request(path=path)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
            self.assertNotIn(TOKEN, body)
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_plan_then_live_then_status(self):
        code, _, text = self.request("POST", "/api/plan", json.dumps(OPTIONS))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(text)["requests_sent"], 0)
        code, _, text = self.request("POST", "/api/search", json.dumps(payload()))
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(text)["ok"])
        code, _, text = self.request()
        self.assertEqual(json.loads(text)["remaining"], 0)
        self.assertNotIn(TOKEN, text)

    def test_missing_or_wrong_control_key_blocked(self):
        for key in ("", "wrong"):
            self.assertEqual(self.request(headers={"X-Control-Key": key})[0], 403)

    def test_bad_host_and_cross_origin_blocked(self):
        for headers in ({"Host": "evil.test"}, {"Origin": "https://evil.test"},
                        {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request(headers=headers)[0], 403)

    def test_wrong_content_type_and_huge_body_rejected(self):
        self.assertEqual(self.request("POST", "/api/plan", "{}", {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("POST", "/api/plan", "{}", {"Content-Length": str(MAX_BODY + 1)})[0], 413)
        self.assertEqual(self.request("POST", "/api/plan", "{}", {"Transfer-Encoding": "chunked"})[0], 400)

    def test_invalid_json_duplicate_keys_and_nan_rejected(self):
        for body in ("no", '{"keyword":"a","keyword":"b"}', '{"keyword":NaN}', "[]"):
            self.assertEqual(self.request("POST", "/api/plan", body)[0], 400)

    def test_no_filesystem_routes_or_query_credentials(self):
        for path in ("/.env", "/../README.md", "/?token=secret", "/api/status?token=secret"):
            code, _, text = self.request(path=path)
            self.assertEqual(code, 404)
            self.assertNotIn("secret", text)

    def test_get_never_launches_search(self):
        self.assertEqual(self.request(path="/api/search")[0], 404)
        self.transport.assert_not_called()

    def test_session_endpoint(self):
        code, _, text = self.request(path="/api/session")
        self.assertEqual(code, 200)
        value = json.loads(text)
        self.assertTrue(value["ok"])
        self.assertEqual(value["mode"], "live")
        self.assertEqual(value["panel_version"], PANEL_VERSION)
        self.assertEqual(value["requests"]["remaining"], 3)
        self.assertFalse(value["account"]["configured"])
        self.assertNotIn(TOKEN, text)

    def test_account_status_endpoint_unconfigured(self):
        code, _, text = self.request(path="/api/account/status")
        self.assertEqual(code, 200)
        value = json.loads(text)
        self.assertFalse(value["configured"])
        self.assertEqual(value["status"], "not_configured")
        self.assertEqual(value["network_calls"], 0)

    def test_account_status_endpoint_configured(self):
        app = ControlApp(connection_profile_value=account_profile(),
                         credentials_file=credentials_file(self))
        server = ControlServer(0, app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/account/status", headers={"X-Control-Key": app.key})
            res = conn.getresponse()
            body = res.read().decode()
            conn.close()
            self.assertEqual(res.status, 200)
            value = json.loads(body)
            self.assertEqual(value["status"], "ok")
            self.assertTrue(value["fingerprint_match"])
            self.assertTrue(value["credentials_read"])
            self.assertEqual(value["account_fingerprint"], account_fingerprint())
            self.assertNotIn(ACCOUNT_SECRET, body)
            self.assertNotIn(ACCOUNT_APP_ID, body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_account_endpoints_require_control_key(self):
        for path in ("/api/session", "/api/account/status"):
            self.assertEqual(self.request(path=path, headers={"X-Control-Key": "wrong"})[0], 403)

    def test_account_profile_endpoints_unconfigured(self):
        code, _, text = self.request(path="/api/account/profile")
        self.assertEqual(code, 200)
        value = json.loads(text)
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"]["code"], "profile_not_configured")
        code, _, text = self.request("POST", "/api/account/profile",
                                     json.dumps(account_profile()))
        self.assertEqual(code, 400)
        value = json.loads(text)
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"]["code"], "profile_not_configured")
        code, _, text = self.request("POST", "/api/account/check", "{}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(text)["status"], "not_configured")

    def test_error_envelope_shape(self):
        code, _, text = self.request("POST", "/api/plan", "no")
        self.assertEqual(code, 400)
        value = json.loads(text)
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"]["code"], "invalid_json")
        self.assertIsInstance(value["error"]["message"], str)
        code, _, text = self.request("POST", "/api/plan", json.dumps({**OPTIONS, "token": TOKEN}))
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "invalid_fields")
        code, _, text = self.request(path="/api/unknown")
        self.assertEqual(code, 404)
        self.assertEqual(json.loads(text)["error"]["code"], "not_found")
        code, _, text = self.request("POST", "/api/search",
                                     json.dumps(payload(confirm_billable=False)))
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "billable_not_confirmed")

    def test_error_envelope_for_session_guard(self):
        code, _, text = self.request(headers={"X-Control-Key": "wrong"})
        self.assertEqual(code, 403)
        value = json.loads(text)
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"]["code"], "session_invalid")

    def test_cors_preflight_not_allowed(self):
        code, headers, _ = self.request("OPTIONS", "/api/search")
        self.assertEqual(code, 501)
        self.assertNotIn("Access-Control-Allow-Origin", headers)


class AccountProfileHTTPTests(ProviderGuard):
    def setUp(self):
        super().setUp()
        self.profile_path = profile_file(self)
        with open(self.profile_path, encoding="utf-8") as handle:
            value = json.load(handle)
        self.app = ControlApp(connection_profile_value=value,
                              credentials_file=credentials_file(self),
                              connection_path=self.profile_path)
        self.server = ControlServer(0, self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def request(self, method="GET", path="/api/account/profile", body=None, headers=None):
        hdr = {"X-Control-Key": self.app.key, "Origin": f"http://127.0.0.1:{self.port}"}
        if body is not None:
            hdr["Content-Type"] = "application/json"
        if headers:
            hdr.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=hdr)
            res = conn.getresponse()
            return res.status, res.read().decode()
        finally:
            conn.close()

    def test_profile_get_save_check_round_trip(self):
        code, text = self.request()
        self.assertEqual(code, 200)
        value = json.loads(text)
        self.assertTrue(value["ok"])
        self.assertTrue(value["editable"])
        self.assertEqual(value["profile"]["account_fingerprint"], account_fingerprint())
        self.assertFalse(value["profile"]["api_contract_confirmed"])
        self.assertNotIn(ACCOUNT_SECRET, text)
        self.assertNotIn(ACCOUNT_APP_ID, text)
        edited = value["profile"]
        edited["api_contract_confirmed"] = True
        code, text = self.request("POST", "/api/account/profile", json.dumps(edited))
        self.assertEqual(code, 200)
        status = json.loads(text)
        self.assertEqual(status["status"], "ok")
        self.assertTrue(status["confirmations"]["api_contract_confirmed"])
        with open(self.profile_path, encoding="utf-8") as handle:
            self.assertTrue(json.load(handle)["api_contract_confirmed"])
        before = Path(self.profile_path).read_bytes()
        code, text = self.request("POST", "/api/account/check", "{}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(text)["status"], "ok")
        self.assertEqual(Path(self.profile_path).read_bytes(), before)
        self.assertNotIn(ACCOUNT_SECRET, text)

    def test_profile_save_secret_bearing_rejected_with_envelope(self):
        before = Path(self.profile_path).read_bytes()
        code, text = self.request("POST", "/api/account/profile",
                                  json.dumps({**account_profile(),
                                              "app_secret": ACCOUNT_SECRET}))
        self.assertEqual(code, 400)
        value = json.loads(text)
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"]["code"], "profile_secret_rejected")
        self.assertNotIn(ACCOUNT_SECRET, text)
        self.assertEqual(Path(self.profile_path).read_bytes(), before)

    def test_profile_endpoints_require_control_key(self):
        self.assertEqual(self.request(headers={"X-Control-Key": "wrong"})[0], 403)
        self.assertEqual(self.request("POST", "/api/account/check", "{}",
                                      {"X-Control-Key": "wrong"})[0], 403)
        self.assertEqual(self.request("POST", "/api/account/profile", "{}",
                                      {"Origin": "https://evil.test"})[0], 403)


if __name__ == "__main__":
    unittest.main()
