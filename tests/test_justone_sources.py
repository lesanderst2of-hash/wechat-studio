"""Synthetic fixtures only. Paid API, DNS and socket access are never permitted."""
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request

from wechat_studio.justone_sources.__main__ import main
from wechat_studio.justone_sources.justone import (
    BASE_URL, MAX_RESPONSE_BYTES, SOURCES, HttpResponse, JustOneClient,
    _NoRedirect, _http, search_plan,
)
from wechat_studio.justone_sources.normalize import normalize

TOKEN = "test-only-private+key/NOT-REAL"


def response(data=None, code=0, status=200):
    if data is None:
        data = {"items": [{"id": "demo-1", "title": "合成测试", "url": "https://example.test/1"}]}
    return HttpResponse(status, json.dumps({"code": code, "data": data}).encode())


class OfflineTest(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket.connect", "socket.getaddrinfo"):
            guard = patch(name, side_effect=AssertionError("network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)
        self.requests = []

    def transport(self, request, timeout):
        self.requests.append(request)
        return response()

    def client(self, **kwargs):
        return JustOneClient(TOKEN, allow_billable=True, transport=self.transport, **kwargs)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_endpoint_contracts(self):
        plans = search_plan("人工智能", sort="latest", period="week")
        self.assertEqual([p["method"] for p in plans], ["POST", "GET", "GET"])
        self.assertEqual([p["path"] for p in plans], ["/api/weixin/search-article/v1",
                         "/api/zhihu/search/v1", "/api/xiaohongshu/search-note/v4"])
        self.assertEqual(plans[0]["fields"]["publishTimeType"], "SEVEN_DAYS")
        self.assertEqual(plans[1]["fields"]["timeInterval"], "a_week")
        self.assertEqual(plans[2]["fields"]["timeFilter"], "ONE_WEEK")
        self.assertNotIn("token", json.dumps(plans))

    def test_sort_time_variants(self):
        for sort in ("relevance", "hot", "latest"):
            for period in ("all", "day", "week", "half_year"):
                self.assertEqual(len(search_plan("test", sort=sort, period=period)), 3)
        self.assertNotIn("sort", search_plan("test")[1]["fields"])
        self.assertNotIn("timeInterval", search_plan("test")[1]["fields"])

    def test_form_and_query_encoding(self):
        self.assertTrue(self.client().search("A&B 中文")["ok"])
        self.assertEqual(len(self.requests), 3)
        for request in self.requests:
            self.assertEqual(urlsplit(request.full_url).netloc, "api.justoneapi.com")
            if request.method == "POST":
                values = parse_qs(request.data.decode(), keep_blank_values=True)
                self.assertEqual(urlsplit(request.full_url).query, "")
                self.assertEqual(request.get_header("Content-type"), "application/x-www-form-urlencoded")
                self.assertEqual(values["cookies_buffer"], [""])
            else:
                values = parse_qs(urlsplit(request.full_url).query)
                self.assertIsNone(request.data)
            self.assertEqual(values["token"], [TOKEN])
            self.assertEqual(values["keyword"], ["A&B 中文"])

    def test_parallel_execution(self):
        barrier = threading.Barrier(3)
        def transport(request, timeout):
            barrier.wait(timeout=3)
            return response()
        result = JustOneClient(TOKEN, allow_billable=True, transport=transport).search("test")
        self.assertTrue(result["ok"])
        self.assertEqual([r["source"] for r in result["results"]], list(SOURCES))

    def test_explicit_permission(self):
        for allowed in (False, 1, "true"):
            with self.assertRaises(ValueError):
                JustOneClient(TOKEN, allow_billable=allowed, transport=self.transport).search("test")
        self.assertEqual(self.requests, [])

    def test_missing_tokens(self):
        for token in ("", " ", "YOUR_API_KEY", "replace_me"):
            with self.assertRaises(ValueError):
                JustOneClient(token, allow_billable=True, transport=self.transport).search("test")
        self.assertEqual(self.requests, [])

    def test_batch_budget(self):
        with self.assertRaises(ValueError):
            self.client(max_requests=2).search("test")
        self.assertEqual(self.requests, [])

    def test_client_lifetime_budget(self):
        client = self.client()
        client.search("one")
        with self.assertRaises(ValueError):
            client.search("two", sources=("zhihu",))
        self.assertEqual(len(self.requests), 3)

    def test_duplicate_platforms(self):
        self.client(max_requests=1).search("test", sources=("zhihu", "zhihu"))
        self.assertEqual(len(self.requests), 1)

    def test_invalid_inputs(self):
        for kwargs in ({"keyword": " "}, {"keyword": "x" * 201},
                       {"keyword": "x", "sources": ()}, {"keyword": "x", "sources": ("bad",)},
                       {"keyword": "x", "sort": "bad"}, {"keyword": "x", "period": "bad"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.client().search(**kwargs)
        self.assertEqual(self.requests, [])

    def test_invalid_limits(self):
        for kwargs in ({"max_requests": 0}, {"max_requests": True}, {"max_requests": 101},
                       {"timeout": float("nan")}, {"timeout": float("inf")}, {"timeout": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.client(**kwargs)

    def test_business_errors_redacted(self):
        for code in (100, 301, 302, 303, 400, 500, 600, 601, 602, 999):
            def fail(request, timeout):
                return HttpResponse(429, json.dumps({"code": code, "message": TOKEN}).encode())
            result = JustOneClient(TOKEN, allow_billable=True, transport=fail).search("test")
            self.assertFalse(result["ok"])
            self.assertEqual(result["results"][0]["error"]["business_code"], code)
            self.assertNotIn(TOKEN, json.dumps(result))

    def test_partial_timeout_no_retry(self):
        def partial(request, timeout):
            self.requests.append(request)
            if "/zhihu/" in request.full_url:
                raise URLError("secret?token=" + TOKEN)
            return response()
        result = JustOneClient(TOKEN, allow_billable=True, transport=partial).search("test")
        self.assertFalse(result["ok"])
        self.assertEqual([r["ok"] for r in result["results"]], [True, False, True])
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(len(result["items"]), 2)
        self.assertNotIn(TOKEN, json.dumps(result))

    def test_bad_responses(self):
        cases = [(HttpResponse(200, b"html", "text/html"), "non_json_response"),
                 (HttpResponse(503, b"offline", "text/plain"), "http_error"),
                 (HttpResponse(200, b"bad-json"), "invalid_json"),
                 (HttpResponse(200, b"[]"), "invalid_envelope"),
                 (HttpResponse(200, b'{"code":1,"code":0}'), "invalid_json"),
                 (HttpResponse(200, b'{"code":false}'), "invalid_envelope"),
                 (HttpResponse(200, b'{"data":[]}'), "invalid_envelope"),
                 (response(status=500), "http_error"),
                 (HttpResponse(200, b"x" * (MAX_RESPONSE_BYTES + 1)), "response_too_large")]
        for value, kind in cases:
            with self.subTest(kind=kind):
                result = JustOneClient(TOKEN, allow_billable=True,
                                       transport=lambda r, t: value).search("test")
                self.assertEqual(result["results"][0]["error"]["kind"], kind)

    def test_unknown_shape_not_empty(self):
        result = JustOneClient(TOKEN, allow_billable=True,
                               transport=lambda r, t: response({"alien": [1]})).search("test")
        self.assertFalse(result["ok"])
        self.assertEqual(result["results"][0]["normalization"]["status"], "unrecognized")

    def test_empty_results(self):
        result = JustOneClient(TOKEN, allow_billable=True,
                               transport=lambda r, t: response([])).search("test")
        self.assertTrue(result["ok"])
        self.assertEqual(result["items"], [])

    def test_raw_response_redaction(self):
        data = {"items": [{"title": TOKEN, "id": "1"}], "token": "other-secret",
                "cookies_buffer": "session-secret", "nested": {"message": quote(TOKEN, safe="")}}
        result = JustOneClient(TOKEN, allow_billable=True,
                               transport=lambda r, t: response(data)).search("test", include_raw=True)
        for value in (TOKEN, quote(TOKEN, safe=""), "other-secret", "session-secret"):
            self.assertNotIn(value, json.dumps(result))
        self.assertIn("provider_data", result["results"][0])
        self.assertNotIn("provider_data", self.client().search("test")["results"][0])

    def test_synthetic_platform_mapping(self):
        data = {"wechat": {"articles": [{"title": "<em>标题</em>", "url": "https://example.test/w"}]},
                "zhihu": {"data": [{"object": {"id": 1, "question": {"title": "问题"}}}]},
                "xiaohongshu": {"items": [{"id": "1", "note_card": {"display_title": "笔记"}}]}}
        for source, value in data.items():
            result = normalize(source, value, "now")
            self.assertEqual(result["status"], "best_effort")
            item = result["items"][0]
            self.assertFalse(item["verified"])
            self.assertEqual(item["rights_status"], "unknown")
            self.assertEqual(item["review_status"], "pending")
            self.assertIsNone(item["published_at_raw"])
            self.assertNotIn("<em>", item["title"])
        self.assertIsNone(normalize("zhihu", data["zhihu"], "now")["items"][0]["url"])

    def test_dedup_and_unsafe_urls(self):
        row = {"id": "same", "title": "标题", "url": "javascript:alert(1)"}
        result = normalize("wechat", [row, row], "now")
        self.assertEqual(result["duplicates"], 1)
        self.assertIsNone(result["items"][0]["url"])
        self.assertEqual(normalize("wechat", [row, {"alien": 1}], "now")["status"], "partial")

    def test_normalization_limit(self):
        result = normalize("wechat", [{"id": i, "title": f"test {i}"} for i in range(80)], "now")
        self.assertEqual(len(result["items"]), 50)
        self.assertTrue(result["truncated"])

    def test_cli_default_offline(self):
        with patch.dict(os.environ, {"JUSTONEAPI_TOKEN": TOKEN}), patch(
                "wechat_studio.justone_sources.__main__.JustOneClient") as client:
            code, out, err = self.cli("test")
        client.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["requests_sent"], 0)
        self.assertNotIn(TOKEN, out + err)

    def test_cli_flag_pair(self):
        for flag in ("--live", "--allow-billable", "--prompt-token"):
            self.assertEqual(self.cli("test", flag)[0], 2)

    def test_cli_missing_token(self):
        with patch.dict(os.environ, {}, clear=True):
            code, _, err = self.cli("test", "--live", "--allow-billable")
        self.assertEqual(code, 2)
        self.assertIn("JUSTONEAPI_TOKEN", err)

    def test_output_protection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "out.json"
            self.assertEqual(self.cli("test", "--output", str(path))[0], 0)
            before = path.read_bytes()
            self.assertEqual(self.cli("test", "--output", str(path))[0], 2)
            self.assertEqual(before, path.read_bytes())
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_output_failure_prevents_requests(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"JUSTONEAPI_TOKEN": TOKEN}):
            path = Path(directory) / "exists.json"
            path.write_text("keep")
            with patch("wechat_studio.justone_sources.__main__.JustOneClient.search") as search:
                code, _, _ = self.cli("test", "--live", "--allow-billable", "--output", str(path))
            search.assert_not_called()
            self.assertEqual(code, 2)

    def test_cli_partial_failure_status(self):
        with patch.dict(os.environ, {"JUSTONEAPI_TOKEN": TOKEN}), patch(
                "wechat_studio.justone_sources.__main__.JustOneClient.search", return_value={"ok": False}):
            self.assertEqual(self.cli("test", "--live", "--allow-billable")[0], 3)

    def test_no_redirect(self):
        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.test/"))

    def test_transport_size_limit(self):
        reply = MagicMock()
        reply.__enter__.return_value = reply
        reply.code, reply.headers, reply.read.return_value = 200, {}, b"{}"
        with patch("wechat_studio.justone_sources.justone.build_opener") as opener:
            opener.return_value.open.return_value = reply
            self.assertEqual(_http(Request(BASE_URL + "/api/zhihu/search/v1"), 120).status, 200)
        reply.read.assert_called_once_with(MAX_RESPONSE_BYTES + 1)

    def test_no_proxy_or_tls_keylog(self):
        reply = MagicMock()
        reply.__enter__.return_value = reply
        reply.code, reply.headers, reply.read.return_value = 200, {}, b"{}"
        with tempfile.TemporaryDirectory() as directory:
            keylog = Path(directory) / "tls.log"
            with patch.dict(os.environ, {"SSLKEYLOGFILE": str(keylog), "HTTPS_PROXY": "http://example.test:1234"}):
                with patch("wechat_studio.justone_sources.justone.build_opener") as opener:
                    opener.return_value.open.return_value = reply
                    _http(Request(BASE_URL + "/api/zhihu/search/v1"), 120)
                proxy, https, redirect = opener.call_args.args
                self.assertEqual(proxy.proxies, {})
                self.assertEqual(https._debuglevel, 0)
                self.assertIsNone(https._context.keylog_filename)
                self.assertTrue(https._context.check_hostname)
                self.assertIsInstance(redirect, _NoRedirect)
                self.assertFalse(keylog.exists())


if __name__ == "__main__":
    unittest.main()
