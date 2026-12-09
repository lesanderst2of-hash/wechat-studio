"""Memory-only transport tests; no network, credentials, live upload or model calls."""

from contextlib import contextmanager
import io
import json
from pathlib import Path
import socket
import ssl
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from wechat_studio.adapter import CapabilityUnconfirmed, InvalidPayload, ResultUnknown
from wechat_studio.wechat_http import WechatHTTPS, _verified_context


ACCOUNT = "wechat-account-" + "a" * 64
TOKEN = "MEMORY_ONLY_TOKEN_private"
PATH = "/cgi-bin/draft/get"
PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))]


def wire(body=b'{"media_id":"memory-draft"}', *, status="200 OK", headers=None):
    headers = headers if headers is not None else [
        ("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(body)))]
    return ("HTTP/1.1 " + status + "\r\n" + "".join(
        key + ": " + value + "\r\n" for key, value in headers)
        + "Connection: close\r\n\r\n").encode() + body


def png():
    def chunk(kind, value):
        return (struct.pack("!I", len(value)) + kind + value
                + struct.pack("!I", zlib.crc32(kind + value)))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!2I5B", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\x80\x90\xa0")) + chunk(b"IEND", b""))


class MemorySocket:
    def __init__(self, data):
        self.stream = io.BytesIO(data)
        self.timeouts, self.targets, self.sent = [], [], []
        self.closed = False

    def settimeout(self, value):
        self.timeouts.append(value)

    def connect(self, target):
        self.targets.append(target)

    def sendall(self, value):
        self.sent.append(value)

    def recv(self, maximum):
        return self.stream.read(maximum)

    def close(self):
        self.closed = True


class StrictMemorySocket(MemorySocket):
    """A memory socket with real-socket close semantics.

    The plain MemorySocket tolerates operations after close(); a real
    SSLSocket raises OSError (EBADF) instead, which is how the live
    `Connection: close` failures hid from the memory wire.
    """

    def _require_open(self):
        if self.closed:
            raise OSError(9, "Bad file descriptor")

    def settimeout(self, value):
        self._require_open()
        super().settimeout(value)

    def recv(self, maximum):
        self._require_open()
        return super().recv(maximum)

    def sendall(self, value):
        self._require_open()
        super().sendall(value)


class VerifiedContext:
    check_hostname = True
    verify_mode = ssl.CERT_REQUIRED

    def __init__(self):
        self.hosts = []

    def wrap_socket(self, raw, *, server_hostname):
        self.hosts.append(server_hostname)
        return raw


@contextmanager
def memory_server(data, *, addresses=None, tls=None, sock=None):
    sock, tls = sock or MemorySocket(data), tls or VerifiedContext()
    with patch("wechat_studio.http_reader.socket.getaddrinfo", return_value=(
            PUBLIC if addresses is None else addresses)) as dns, \
         patch("wechat_studio.http_reader.socket.socket", return_value=sock) as sockets, \
         patch("wechat_studio.wechat_http._verified_context", return_value=tls):
        yield sock, tls, dns, sockets


class WechatHTTPTests(unittest.TestCase):
    def client(self, **changes):
        return WechatHTTPS(ACCOUNT, allow_network=True, **changes)

    def call(self, client=None, **changes):
        values = {"query": {"access_token": TOKEN}, "json": {"media_id": "memory-draft"}}
        values.update(changes)
        return (client or self.client()).request("POST", PATH, **values)

    def test_default_and_check_access_are_io_free(self):
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns, \
             patch("wechat_studio.http_reader.socket.socket") as sockets:
            client = WechatHTTPS(ACCOUNT)
            self.assertFalse(client.simulation)
            self.assertEqual(client.account_fingerprint, ACCOUNT)
            self.assertEqual(client.server_identity, ACCOUNT)
            with self.assertRaises(CapabilityUnconfirmed):
                client.check_access()
            with self.assertRaises(CapabilityUnconfirmed):
                self.call(client)
            self.client().check_access()
        dns.assert_not_called()
        sockets.assert_not_called()
        self.assertEqual(client.calls, [])

    def test_verified_context_never_adopts_or_creates_environment_keylog_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            keylog = Path(temporary) / "must-not-be-created.keylog"
            with patch.dict("os.environ", {"SSLKEYLOGFILE": str(keylog)}), \
                 patch("ssl.create_default_context", side_effect=AssertionError(
                     "credential transport must not consult the keylog environment")):
                context = _verified_context()
                self.assertIsNone(context.keylog_filename)
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
                self.assertFalse(keylog.exists())
            self.assertFalse(keylog.exists())

    def test_default_network_gate_does_not_construct_tls_or_touch_keylog(self):
        with patch("wechat_studio.wechat_http._verified_context") as factory:
            with self.assertRaises(CapabilityUnconfirmed):
                self.call(WechatHTTPS(ACCOUNT))
        factory.assert_not_called()

    def test_connect_refuses_an_unexpected_keylogging_context_before_socket(self):
        tls = VerifiedContext()
        tls.keylog_filename = "/memory-only-unexpected-keylog"
        with memory_server(wire(), tls=tls) as (sock, _, _, sockets):
            with self.assertRaises(ResultUnknown):
                self.call()
        sockets.assert_not_called()
        self.assertEqual(sock.sent, [])
        self.assertEqual(tls.hosts, [])

    def test_revocation_during_dns_prevents_connection_and_dispatch(self):
        client = self.client()

        def resolve_then_revoke(*_args, **_kwargs):
            client.allow_network = False
            return PUBLIC

        with memory_server(wire()) as (sock, _, _, sockets), \
             patch("wechat_studio.http_reader.socket.getaddrinfo", side_effect=resolve_then_revoke):
            with self.assertRaises(ResultUnknown):
                self.call(client)
        sockets.assert_not_called()
        self.assertEqual(sock.targets, [])
        self.assertEqual(sock.sent, [])
        self.assertEqual(client.request_count, 0)

    def test_revocation_during_context_construction_prevents_connection(self):
        client = self.client()
        tls = VerifiedContext()

        def context_then_revoke():
            client.allow_network = False
            return tls

        with memory_server(wire()) as (sock, _, _, sockets), \
             patch("wechat_studio.wechat_http._verified_context", side_effect=context_then_revoke):
            with self.assertRaises(ResultUnknown):
                self.call(client)
        sockets.assert_not_called()
        self.assertEqual(sock.sent, [])
        self.assertEqual(tls.hosts, [])

    def test_revocation_after_tcp_connect_prevents_tls_and_credential_bytes(self):
        client = self.client()
        sock = MemorySocket(wire())
        original_connect = sock.connect

        def connect_then_revoke(target):
            original_connect(target)
            client.allow_network = False

        sock.connect = connect_then_revoke
        with memory_server(wire(), sock=sock) as (_, tls, _, _):
            with self.assertRaises(ResultUnknown):
                self.call(client)
        self.assertEqual(tls.hosts, [])
        self.assertEqual(sock.sent, [])
        self.assertTrue(sock.closed)

    def test_revocation_during_tls_prevents_request_dispatch(self):
        client = self.client()
        tls = VerifiedContext()
        original_wrap = tls.wrap_socket

        def wrap_then_revoke(raw, *, server_hostname):
            wrapped = original_wrap(raw, server_hostname=server_hostname)
            client.allow_network = False
            return wrapped

        tls.wrap_socket = wrap_then_revoke
        with memory_server(wire(), tls=tls) as (sock, _, _, _):
            with self.assertRaises(ResultUnknown):
                self.call(client)
        self.assertEqual(sock.sent, [])
        self.assertTrue(sock.closed)

    def test_revocation_after_headers_blocks_token_secret_body_without_replay(self):
        client = self.client()
        sock = MemorySocket(wire())
        original_send = sock.sendall

        def send_then_revoke(value):
            original_send(value)
            client.allow_network = False

        sock.sendall = send_then_revoke
        with memory_server(wire(), sock=sock):
            with self.assertRaises(ResultUnknown):
                client.request("POST", "/cgi-bin/stable_token", json={
                    "grant_type": "client_credential", "appid": "MEMORY_ACCOUNT",
                    "secret": "MEMORY_SECRET_MUST_NOT_BE_SENT", "force_refresh": False})
        sent = b"".join(sock.sent)
        self.assertEqual(sent.count(b"POST "), 1)
        self.assertNotIn(b"MEMORY_ACCOUNT", sent)
        self.assertNotIn(b"MEMORY_SECRET_MUST_NOT_BE_SENT", sent)
        self.assertTrue(sent.endswith(b"\r\n\r\n"))
        self.assertTrue(sock.closed)
        self.assertEqual(client.request_count, 1)

    def test_constructor_limits_and_account_identity(self):
        for changes in ({"allow_network": 1}, {"timeout": True}, {"timeout": 0},
                        {"timeout": 61}, {"timeout": float("nan")},
                        {"max_bytes": True}, {"max_bytes": 0}, {"max_bytes": 1_000_001}):
            with self.subTest(changes=changes), self.assertRaises(InvalidPayload):
                WechatHTTPS(ACCOUNT, **changes)
        for account in (None, "secret", "wechat-account-" + "A" * 64, "https://api.weixin.qq.com"):
            with self.subTest(account=account), self.assertRaises(InvalidPayload):
                WechatHTTPS(account)

    def test_fixed_host_dns_tls_and_safe_headers(self):
        client = self.client()
        with memory_server(wire()) as (sock, tls, dns, sockets):
            result = self.call(client)
        self.assertEqual(result, {"media_id": "memory-draft"})
        self.assertEqual(sock.targets, [("8.8.8.8", 443)])
        self.assertEqual(tls.hosts, ["api.weixin.qq.com"])
        dns.assert_called_once_with("api.weixin.qq.com", 443, type=socket.SOCK_STREAM)
        sockets.assert_called_once()
        self.assertEqual((client.request_count, client.dns_lookups), (1, 1))
        self.assertTrue(sock.closed)
        request = b"".join(sock.sent).decode()
        self.assertIn("POST /cgi-bin/draft/get?access_token=" + TOKEN + " HTTP/1.1", request)
        self.assertIn("Host: api.weixin.qq.com", request)
        self.assertIn("Accept-Encoding: identity", request)
        for name in ("Cookie:", "Authorization:", "Proxy-Authorization:"):
            self.assertNotIn(name, request)
        self.assertTrue(all(0 < value <= 10 for value in sock.timeouts))
        self.assertNotIn(TOKEN, repr(client))
        self.assertNotIn(TOKEN, json.dumps(client.calls))
        self.assertEqual(client.calls[0]["status"], "ok")

    def test_proxy_environment_cannot_change_connection(self):
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://127.0.0.1:9999",
                                      "HTTP_PROXY": "http://127.0.0.1:9999"}, clear=True), \
             memory_server(wire()) as (sock, _, _, _):
            self.call()
        self.assertEqual(sock.targets, [("8.8.8.8", 443)])

    def test_routes_methods_and_host_injection_fail_before_dns(self):
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            for path in ("/cgi-bin/freepublish/submit", "/cgi-bin/message/mass/sendall",
                         "https://api.weixin.qq.com/cgi-bin/draft/get", "//other.example/a",
                         "/cgi-bin/draft/get?access_token=x", "/cgi-bin/draft/get#fragment",
                         "/cgi-bin/draft/get\r\nHost: private"):
                with self.subTest(path=path), self.assertRaises(InvalidPayload):
                    self.client().request("POST", path, query={"access_token": TOKEN}, json={})
            for method in ("GET", "post", "PUT", "DELETE"):
                with self.subTest(method=method), self.assertRaises(InvalidPayload):
                    self.client().request(method, PATH, query={"access_token": TOKEN}, json={})
        dns.assert_not_called()

    def test_request_query_headers_and_body_are_strict(self):
        cases = [
            {"query": None}, {"query": {"access_token": TOKEN, "extra": "x"}},
            {"query": {"access_token": TOKEN, "type": "image"}},
            {"query": {"access_token": "x\r\nHost: bad"}},
            {"headers": {"Authorization": "Bearer private"}},
            {"headers": {"Cookie": "session=private"}},
            {"headers": {"Host": "other.example"}},
            {"headers": {"Content-Length": "1"}},
            {"body": b"private"}, {"json": [1]},
            {"json": {"value": float("nan")}}, {"json": {"value": float("inf")}},
            {"json": {"large": "x" * 500_001}},
        ]
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            for changes in cases:
                with self.subTest(changes=list(changes)), self.assertRaises(InvalidPayload):
                    self.call(**changes)
        dns.assert_not_called()

    def test_token_request_has_fixed_fields_and_never_retains_secret(self):
        credentials = {"grant_type": "client_credential", "appid": "MEMORY_ACCOUNT",
                       "secret": "MEMORY_PRIVATE_SECRET", "force_refresh": False}
        client = self.client()
        with memory_server(wire(b'{"access_token":"MEMORY_NEW_TOKEN","expires_in":7200}')):
            result = client.request("POST", "/cgi-bin/stable_token", json=credentials)
        self.assertEqual(result["access_token"], "MEMORY_NEW_TOKEN")
        self.assertNotIn("MEMORY_PRIVATE_SECRET", repr(client.__dict__))
        self.assertNotIn("MEMORY_NEW_TOKEN", repr(client.__dict__))
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            cases = [{**credentials, "force_refresh": True},
                     {**credentials, "force_refresh": 0},
                     {**credentials, "grant_type": "other"},
                     {**credentials, "extra": "x"}, {**credentials, "secret": "a\nb"}]
            for document in cases:
                with self.assertRaises(InvalidPayload):
                    client.request("POST", "/cgi-bin/stable_token", json=document)
            with self.assertRaises(InvalidPayload):
                client.request("POST", "/cgi-bin/stable_token", query={"access_token": TOKEN},
                               json=credentials)
        dns.assert_not_called()

    def test_media_only_bounded_single_png_multipart(self):
        boundary = "wechat-studio-" + "a" * 24
        prefix = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
                  'filename="image.png"\r\nContent-Type: image/png\r\n\r\n').encode()
        suffix = ("\r\n--" + boundary + "--\r\n").encode()
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
        body = prefix + png() + suffix
        for path, query in (("/cgi-bin/material/add_material", {"access_token": TOKEN,
                                                               "type": "image"}),
                            ("/cgi-bin/media/uploadimg", {"access_token": TOKEN})):
            with self.subTest(path=path), memory_server(wire()):
                self.client().request("POST", path, query=query, body=body, headers=headers)
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            for bad in (body + b"suffix", b"x" * 5_001_001,
                        prefix + b"\x89PNG\r\n\x1a\nMEMORY" + suffix,
                        prefix + b"\x89PNG\r\n\x1a\n" + ("\r\n--" + boundary).encode()
                        + b"injected" + suffix):
                with self.assertRaises(InvalidPayload):
                    self.client().request("POST", "/cgi-bin/media/uploadimg",
                                          query={"access_token": TOKEN}, body=bad, headers=headers)
            with self.assertRaises(InvalidPayload):
                self.client().request("POST", "/cgi-bin/media/uploadimg",
                                      query={"access_token": TOKEN}, json={}, body=body, headers=headers)
            with self.assertRaises(InvalidPayload):
                self.client().request("POST", "/cgi-bin/material/add_material",
                                      query={"access_token": TOKEN}, body=body, headers=headers)
        dns.assert_not_called()

    def test_inline_upload_rejects_images_of_one_megabyte_or_more(self):
        # Official uploadimg limit: image below 1 MB. The same bytes remain
        # acceptable as permanent material, whose documented cap is larger.
        def chunk(kind, value):
            return (struct.pack("!I", len(value)) + kind + value
                    + struct.pack("!I", zlib.crc32(kind + value)))

        raw = b"".join(b"\x00" + b"\x80\x90\xa0" * 700 for _ in range(500))
        big = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!2I5B", 700, 500, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(raw, 0)) + chunk(b"IEND", b""))
        self.assertGreaterEqual(len(big), 1_000_000)
        boundary = "wechat-studio-" + "b" * 24
        prefix = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
                  'filename="image.png"\r\nContent-Type: image/png\r\n\r\n').encode()
        suffix = ("\r\n--" + boundary + "--\r\n").encode()
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
        body = prefix + big + suffix
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            with self.assertRaises(InvalidPayload):
                self.client().request("POST", "/cgi-bin/media/uploadimg",
                                      query={"access_token": TOKEN}, body=body, headers=headers)
        dns.assert_not_called()
        with memory_server(wire(b'{"media_id":"MEMORY_COVER"}')):
            result = self.client().request(
                "POST", "/cgi-bin/material/add_material",
                query={"access_token": TOKEN, "type": "image"}, body=body, headers=headers)
        self.assertEqual(result["media_id"], "MEMORY_COVER")

    def test_private_dns_and_mixed_answers_cannot_connect(self):
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))
        for records in ([private], PUBLIC + [private]):
            with self.subTest(records=records), memory_server(wire(), addresses=records) as (_, _, _, sockets):
                with self.assertRaises(ResultUnknown):
                    self.call()
                sockets.assert_not_called()

    def test_tls_verification_is_mandatory_and_failure_never_retries(self):
        for flag, mode in ((False, ssl.CERT_REQUIRED), (True, ssl.CERT_NONE)):
            context = VerifiedContext()
            context.check_hostname, context.verify_mode = flag, mode
            with memory_server(wire(), tls=context) as (_, _, _, sockets):
                with self.assertRaises(ResultUnknown):
                    self.call()
                sockets.assert_not_called()
        context = VerifiedContext()
        context.wrap_socket = lambda *args, **kwargs: (_ for _ in ()).throw(
            ssl.SSLCertVerificationError("secret=" + TOKEN))
        with memory_server(wire(), tls=context) as (sock, _, dns, sockets):
            with self.assertRaisesRegex(ResultUnknown, "^result_unknown$") as caught:
                self.call()
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__)
            self.assertEqual(len(sock.targets), 1)
            sockets.assert_called_once()
            dns.assert_called_once()
            self.assertTrue(sock.closed)

    def test_write_is_sent_once_and_timeout_is_unknown(self):
        sock = MemorySocket(wire())
        sock.recv = lambda maximum: (_ for _ in ()).throw(TimeoutError("secret=" + TOKEN))
        client = self.client()
        with memory_server(wire(), sock=sock) as (_, _, dns, sockets):
            with self.assertRaisesRegex(ResultUnknown, "^result_unknown$"):
                self.call(client)
        sent = b"".join(sock.sent)
        self.assertEqual(sent.count(b"POST "), 1)
        self.assertEqual(client.request_count, 1)
        dns.assert_called_once()
        sockets.assert_called_once()
        self.assertNotIn(TOKEN, json.dumps(client.calls))

    def test_deadline_includes_trickling_headers(self):
        clock = [0.0]
        sock = MemorySocket(wire())

        def trickle(maximum):
            clock[0] += .02
            return sock.stream.read(min(1, maximum))

        sock.recv = trickle
        with patch("wechat_studio.wechat_http.time.monotonic", side_effect=lambda: clock[0]), \
             memory_server(wire(), sock=sock):
            with self.assertRaises(ResultUnknown):
                self.call(self.client(timeout=.1))
        self.assertLessEqual(clock[0], .12)
        self.assertTrue(sock.closed)
        self.assertEqual(b"".join(sock.sent).count(b"POST "), 1)

    def test_redirect_status_cookie_compression_and_headers_are_unknown(self):
        cases = [
            wire(status="302 Found", headers=[("Location", "https://other.example/secret")]),
            wire(status="401 Unauthorized"), wire(status="429 Too Many Requests"),
            wire(status="500 Server Error"),
            wire(headers=[("Content-Type", "application/json"), ("Set-Cookie", "secret=private")]),
            wire(headers=[("Content-Type", "application/json"), ("Content-Encoding", "gzip")]),
            wire(headers=[("Content-Type", "application/json"), ("Content-Length", "1"),
                          ("Content-Length", "1")]),
            wire(headers=[("Content-Type", "text/html")]),
            wire(headers=[("Content-Type", "application/json; charset=gbk")]),
            wire(headers=[("Content-Type", "application/json; encoding=gbk")]),
            wire(headers=[("Content-Type", "text/plain; charset=gbk")]),
            wire(headers=[("Content-Type", "application/json"), ("Content-Length", "999999999999")]),
            wire(headers=[("Content-Type", "application/json"), ("X-Large", "a" * 33_000)]),
            wire(headers=[("Content-Type", "application/json"), ("X-Control", "private\x00")]),
            wire(headers=[("Content-Type", "application/json"), ("Transfer-Encoding", "gzip")]),
            wire(headers=[("Content-Type", "application/json"), ("Transfer-Encoding", "chunked"),
                          ("Content-Length", "1")]),
        ]
        for data in cases:
            with self.subTest(data=data[:60]), memory_server(data) as (_, _, dns, sockets):
                with self.assertRaises(ResultUnknown):
                    self.call()
                dns.assert_called_once()
                sockets.assert_called_once()

    def test_wechat_encoding_parameter_content_type_is_accepted(self):
        # Regression (live, 2026-10-26): api.weixin.qq.com answers with
        # "Content-Type: application/json; encoding=utf-8" — an "encoding"
        # parameter where the standard spelling is "charset". The strict
        # charset-only check rejected every real response as ResultUnknown,
        # which the token manager then masked as a failed token request.
        body = b'{"media_id":"memory-draft"}'
        data = wire(body, headers=[("Content-Type", "application/json; encoding=utf-8"),
                                   ("Content-Length", str(len(body)))])
        with memory_server(data):
            self.assertEqual(self.call(), {"media_id": "memory-draft"})

    def test_text_plain_content_type_is_accepted(self):
        # Regression (live, 2026-10-26): the draft endpoints answer with
        # "Content-Type: text/plain" and a JSON body (observed on
        # draft/batchget). The application/json-only check rejected every
        # draft call as ResultUnknown even though the account, the token
        # and the draft permission were all fine.
        body = b'{"total_count":0,"item_count":0,"item":[]}'
        data = wire(body, headers=[("Content-Type", "text/plain"),
                                   ("Content-Length", str(len(body)))])
        with memory_server(data):
            self.assertEqual(self.call(), {"total_count": 0, "item_count": 0, "item": []})

    def test_connection_close_does_not_close_raw_socket(self):
        # Regression (live, 2026-10-26): http.client closes the connection
        # when a `Connection: close` response begins, before the body is
        # read. With a real socket, the transport's next settimeout then
        # failed with EBADF and every live call reported ResultUnknown.
        # The deadline socket must defer the raw close to the stream.
        import time

        from wechat_studio.wechat_http import _DeadlineSocket

        raw = MemorySocket(b"")
        sock = _DeadlineSocket(raw, time.monotonic() + 60, 1_000_000)
        stream = sock.makefile("rb")
        sock.close()  # http.client's will_close close, mid-response
        self.assertFalse(raw.closed)
        sock.settimeout(1)  # the transport re-arms the deadline per read
        stream.close()
        self.assertTrue(raw.closed)

    def test_real_socket_close_semantics_do_not_break_reads(self):
        # Regression (live, 2026-10-26): every real WeChat response is
        # `Connection: close`. http.client closes the connection before
        # the body is read, and the completing read closes it again;
        # with real-socket semantics (EBADF after close) the transport's
        # per-read deadline re-arm killed every live call. The strict
        # socket makes the memory wire behave like the real one.
        sock = StrictMemorySocket(wire())
        with memory_server(wire(), sock=sock):
            self.assertEqual(self.call(), {"media_id": "memory-draft"})
        self.assertTrue(sock.closed)

    def test_response_bounds_json_utf8_and_duplicates(self):
        for body in (b"", b"[1]", b"null", b'{"a":1,"a":2}', b'{"a":NaN}',
                     b'{"a":Infinity}', b'{"a":1e999}', b'{"a":"\xff"}',
                     b'{"errcode":true}', b'{"errcode":"40014"}',
                     b'{"errcode":2147483648}', b'{"large":"' + b"x" * 1000 + b'"}'):
            with self.subTest(body=body[:60]), memory_server(wire(body)):
                with self.assertRaises(ResultUnknown):
                    self.call(self.client(max_bytes=500))
        with memory_server(wire(b'{"large":"' + b"x" * 1000 + b'"}', headers=[
                ("Content-Type", "application/json")])):
            with self.assertRaises(ResultUnknown):
                self.call(self.client(max_bytes=500))
        with memory_server(wire(b'{"a":1}', headers=[
                ("Content-Type", "application/json"), ("Content-Length", "99")])):
            with self.assertRaises(ResultUnknown):
                self.call()

    def test_external_error_text_and_echoed_fields_do_not_escape(self):
        body = json.dumps({"errcode": 40014, "errmsg": "private=" + TOKEN,
                           "request_echo": TOKEN}).encode()
        client = self.client()
        with memory_server(wire(body)):
            result = self.call(client)
        self.assertEqual(result, {"errcode": 40014})
        self.assertNotIn(TOKEN, repr(result) + repr(client.__dict__))
        with memory_server(wire(b'{"errcode":0,"errmsg":"private","ok":true}')):
            self.assertEqual(self.call(), {"errcode": 0, "ok": True})

    def test_dns_failure_never_writes_or_exposes_exception(self):
        client = self.client()
        with patch("wechat_studio.http_reader.socket.getaddrinfo",
                   side_effect=OSError("private=" + TOKEN)), \
             patch("wechat_studio.http_reader.socket.socket") as sockets:
            with self.assertRaisesRegex(ResultUnknown, "^result_unknown$"):
                self.call(client)
        sockets.assert_not_called()
        self.assertEqual(client.request_count, 0)
        self.assertEqual(client.dns_lookups, 1)
        self.assertNotIn(TOKEN, repr(client.__dict__))

    def test_all_permitted_draft_routes_use_one_post(self):
        for path in ("/cgi-bin/draft/add", "/cgi-bin/draft/update", "/cgi-bin/draft/get",
                     "/cgi-bin/draft/batchget"):
            with self.subTest(path=path), memory_server(wire()) as (sock, _, _, _):
                self.client().request("POST", path, query={"access_token": TOKEN}, json={"id": "local"})
                self.assertEqual(b"".join(sock.sent).count(b"POST "), 1)


if __name__ == "__main__":
    unittest.main()
