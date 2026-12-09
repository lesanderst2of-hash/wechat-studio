"""Memory-only wire tests: no Internet, account, real TLS socket or credentials."""

from contextlib import contextmanager
from datetime import datetime, timezone
import io
import hashlib
import json
from pathlib import Path
import socket
import ssl
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from wechat_studio.collection import (MockSourceTransport, collect_sources, enrich_topic,
                                      fixture_transport, load_fixture_sources)
from wechat_studio.config import settings
from wechat_studio.http_reader import PublicHTTPSReader
from wechat_studio.safety import WorkflowError
from wechat_studio.sources import select_topic
from wechat_studio.sources import fetch_original
from wechat_studio.store import Store


PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]
NOW = datetime(2026, 10, 19, 4, tzinfo=timezone.utc)
URL = "https://example.com/feed.xml"


def wire(body=b"public text", *, status="200 OK", headers=None):
    headers = headers if headers is not None else [
        ("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(body)))]
    head = "HTTP/1.1 " + status + "\r\n" + "".join(k + ": " + v + "\r\n" for k, v in headers)
    return (head + "Connection: close\r\n\r\n").encode() + body


class MemorySocket:
    def __init__(self, data):
        self.data = data
        self.timeouts, self.targets, self.sent = [], [], []
        self.closed = False

    def settimeout(self, value):
        self.timeouts.append(value)

    def connect(self, target):
        self.targets.append(target)

    def sendall(self, value):
        self.sent.append(value)

    def makefile(self, mode):
        return io.BytesIO(self.data)

    def close(self):
        self.closed = True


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
    sock = sock or MemorySocket(data)
    tls = tls or VerifiedContext()
    with patch("wechat_studio.http_reader.socket.getaddrinfo", return_value=(
            PUBLIC if addresses is None else addresses)) as dns, \
         patch("wechat_studio.http_reader.socket.socket", return_value=sock) as sockets, \
         patch("wechat_studio.http_reader.ssl.create_default_context", return_value=tls):
        yield sock, tls, dns, sockets


class PublicReaderTests(unittest.TestCase):
    def reader(self, **changes):
        return PublicHTTPSReader(["example.com"], allow_network=True, **changes)

    def test_legacy_original_read_uses_same_boundary_and_hashes_raw_document(self):
        body = b"<p>Visible public text</p><script>hidden source code</script>"
        with memory_server(wire(body, headers=[("Content-Type", "text/html")])):
            result = fetch_original(URL, ["example.com"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["simulation"])
        self.assertEqual(result["document_sha256"], hashlib.sha256(body).hexdigest())
        self.assertNotIn("hidden", result["excerpt"])
        multicast = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("224.0.0.1", 443))]
        with memory_server(wire(), addresses=multicast) as (_, _, _, sockets):
            with self.assertRaisesRegex(WorkflowError, "source_private_destination"):
                fetch_original(URL, ["example.com"])
        sockets.assert_not_called()

    def test_constructor_and_default_read_never_resolve_or_connect(self):
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns, \
             patch("wechat_studio.http_reader.socket.socket") as sockets:
            reader = PublicHTTPSReader(["example.com"])
            self.assertEqual(reader.request_count, 0)
            with self.assertRaisesRegex(WorkflowError, "source_network_disabled"):
                reader.read(URL)
        dns.assert_not_called()
        sockets.assert_not_called()
        self.assertEqual(reader.network_calls, 0)

    def test_nonempty_valid_allowlist_and_limits_are_required(self):
        for domains in ([], None, "example.com", ["127.0.0.1"], ["example.com/path"]):
            with self.subTest(domains=domains):
                with self.assertRaises(WorkflowError):
                    PublicHTTPSReader(domains)
        for changes in ({"allow_network": 1}, {"timeout": 0}, {"timeout": float("nan")},
                        {"timeout": 61}, {"max_bytes": True}, {"max_bytes": 1_000_001}):
            with self.subTest(changes=changes):
                with self.assertRaises(WorkflowError):
                    PublicHTTPSReader(["example.com"], **changes)

    def test_public_dns_is_pinned_and_tls_uses_original_hostname(self):
        reader = self.reader()
        with memory_server(wire()) as (sock, tls, dns, sockets):
            result = reader.read(URL)
        self.assertEqual(result["body"], b"public text")
        self.assertEqual(result["content_type"], "text/plain; charset=utf-8")
        self.assertEqual(sock.targets, [("93.184.216.34", 443)])
        self.assertEqual(tls.hosts, ["example.com"])
        dns.assert_called_once_with("example.com", 443, type=socket.SOCK_STREAM)
        sockets.assert_called_once()
        self.assertTrue(sock.closed)
        self.assertTrue(all(0 < timeout <= 10 for timeout in sock.timeouts))
        self.assertEqual((reader.network_calls, reader.dns_lookups), (1, 1))
        request = b"".join(sock.sent).decode()
        self.assertIn("GET /feed.xml HTTP/1.1", request)
        self.assertIn("Host: example.com", request)
        self.assertIn("Accept-Encoding: identity", request)
        for name in ("Authorization:", "Cookie:", "Proxy-Authorization:"):
            self.assertNotIn(name, request)

    def test_proxy_environment_is_ignored(self):
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://127.0.0.1:9999",
                                      "HTTP_PROXY": "http://127.0.0.1:9999"}, clear=True), \
             memory_server(wire()) as (sock, _, _, _):
            self.reader().read(URL)
        self.assertEqual(sock.targets, [("93.184.216.34", 443)])

    def test_private_mixed_multicast_and_transition_dns_are_rejected(self):
        bad_records = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("169.254.169.254", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("224.0.0.1", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("::ffff:8.8.8.8", 443, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("64:ff9b::a00:1", 443, 0, 0)),
        ]
        for bad in bad_records:
            with self.subTest(address=bad[4][0]):
                reader = self.reader()
                with memory_server(wire(), addresses=PUBLIC + [bad]) as (_, _, _, sockets):
                    with self.assertRaisesRegex(WorkflowError, "source_private_destination"):
                        reader.read(URL)
                    sockets.assert_not_called()
                self.assertEqual(reader.network_calls, 0)

    def test_dns_rebinding_cannot_trigger_a_second_resolution(self):
        with memory_server(wire()) as (sock, _, dns, _):
            dns.side_effect = [PUBLIC, [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                                         "", ("127.0.0.1", 443))]]
            self.reader().read(URL)
        self.assertEqual(dns.call_count, 1)
        self.assertEqual(sock.targets, [("93.184.216.34", 443)])

    def test_dns_failure_and_timeout_never_dispatch_get(self):
        reader = self.reader()
        with patch("wechat_studio.http_reader.socket.getaddrinfo", side_effect=OSError("secret detail")), \
             patch("wechat_studio.http_reader.socket.socket") as sockets:
            with self.assertRaisesRegex(WorkflowError, "source_dns_failed"):
                reader.read(URL)
        sockets.assert_not_called()
        gate = Event()
        try:
            with patch("wechat_studio.http_reader.socket.getaddrinfo",
                       side_effect=lambda *args, **kwargs: (gate.wait(1), PUBLIC)[1]), \
                 patch("wechat_studio.http_reader.socket.socket") as sockets:
                with self.assertRaisesRegex(WorkflowError, "source_timeout"):
                    self.reader(timeout=.03).read(URL)
                sockets.assert_not_called()
        finally:
            gate.set()

    def test_unapproved_or_credential_urls_fail_before_dns(self):
        reader = self.reader()
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            for url in ("http://example.com/a", "https://other.example.org/a",
                        "https://example.com:8443/a", "https://user:password@example.com/a",
                        "https://example.com/a?access_token=private", "https://example.com/a#fragment",
                        "https://127.0.0.1/a"):
                with self.subTest(url=url):
                    with self.assertRaises(WorkflowError):
                        reader.read(url)
        dns.assert_not_called()

    def test_tls_validation_failure_is_fixed_and_never_retried(self):
        tls = VerifiedContext()
        tls.wrap_socket = lambda *args, **kwargs: (_ for _ in ()).throw(
            ssl.SSLCertVerificationError("private certificate diagnostics"))
        reader = self.reader()
        with memory_server(wire(), tls=tls) as (sock, _, dns, sockets):
            with self.assertRaisesRegex(WorkflowError, "^source_tls_verification_failed$"):
                reader.read(URL)
        self.assertEqual(reader.network_calls, 1)
        self.assertEqual(len(sock.targets), 1)
        self.assertEqual(sockets.call_count, 1)
        self.assertEqual(dns.call_count, 1)
        self.assertNotIn("private", json.dumps(reader.events))

    def test_redirect_auth_cookie_and_compression_never_fall_back(self):
        cases = [
            (wire(status="302 Found", headers=[("Location", "https://example.com/next")]),
             "source_redirect_refused"),
            (wire(status="401 Unauthorized"), "source_auth_refused"),
            (wire(headers=[("Content-Type", "text/plain"), ("Set-Cookie", "session=private")]),
             "source_cookie_refused"),
            (wire(headers=[("Content-Type", "text/plain"), ("Content-Encoding", "gzip")]),
             "source_compression_refused"),
            (wire(status="429 Too Many Requests"), "source_http_status"),
        ]
        for data, reason in cases:
            with self.subTest(reason=reason), memory_server(data) as (sock, _, dns, sockets):
                reader = self.reader()
                with self.assertRaisesRegex(WorkflowError, reason):
                    reader.read(URL)
                self.assertEqual(reader.network_calls, 1)
                self.assertEqual(sockets.call_count, 1)
                self.assertEqual(dns.call_count, 1)
                self.assertTrue(sock.closed)

    def test_response_size_content_type_encoding_and_completeness(self):
        cases = [
            (wire(b"12345"), 4, "source_size_limit"),
            (wire(b"12345", headers=[("Content-Type", "text/plain")]), 4, "source_size_limit"),
            (wire(headers=[("Content-Type", "image/png")]), 100, "source_content_type"),
            (wire(headers=[]), 100, "source_content_type"),
            (wire(headers=[("Content-Type", "text/plain; charset=gbk")]), 100, "source_encoding"),
            (wire(b"\xff", headers=[("Content-Type", "text/plain")]), 100, "source_encoding"),
            (wire(b"", headers=[("Content-Type", "text/plain")]), 100, "source_empty_response"),
            (wire(b"abc", headers=[("Content-Type", "text/plain"), ("Content-Length", "5")]),
             100, "source_incomplete_response"),
            (wire(headers=[("Content-Type", "text/plain"), ("Content-Type", "text/html")]),
             100, "source_headers_invalid"),
            (wire(headers=[("Content-Type", "text/plain"), ("Transfer-Encoding", "chunked"),
                           ("Content-Length", "1")]), 100, "source_headers_invalid"),
        ]
        for data, limit, reason in cases:
            with self.subTest(reason=reason), memory_server(data):
                with self.assertRaisesRegex(WorkflowError, reason):
                    self.reader(max_bytes=limit).read(URL)

    def test_events_and_logs_contain_only_fixed_reasons_and_counts(self):
        reader = self.reader()
        secret_url = "https://example.com/path?access_token=never-log-this-value"
        with self.assertLogs("wechat_studio.http_reader", level="INFO") as logs:
            with self.assertRaises(WorkflowError):
                reader.read(secret_url)
        recorded = json.dumps(reader.events) + " ".join(logs.output)
        self.assertNotIn("never-log-this-value", recorded)
        self.assertNotIn("https://", recorded)
        self.assertEqual(set(reader.events[0]), {"reason", "request_count", "dns_lookups"})


class PublicCollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "source.sqlite3")
        self.addCleanup(self.store.close)
        self.cfg = settings()
        self.cfg.update(source_network_enabled=True, source_allowed_domains=["example.com"])
        self.spec = {"id": "public-rss", "kind": "rss", "url": URL,
                     "allowed_domains": ["example.com"], "publisher": "Test publisher",
                     "origin_id": "test-publisher", "primary": True, "category": "ai_tools",
                     "enabled": True, "max_age_hours": 24}

    def feed(self, url="https://example.com/story"):
        return ("<rss><channel><item><title>A documented update</title><link>" + url +
                "</link><pubDate>Mon, 19 Oct 2026 00:00:00 GMT</pubDate>"
                "<description>Unverified RSS summary</description></item></channel></rss>").encode()

    def test_real_collection_needs_explicit_config_call_and_reader_gates(self):
        for cfg_on, call_on, reader_on in ((False, True, True), (True, False, True), (True, True, False)):
            with self.subTest(gates=(cfg_on, call_on, reader_on)):
                self.cfg["source_network_enabled"] = cfg_on
                reader = PublicHTTPSReader(["example.com"], allow_network=reader_on)
                with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
                    with self.assertRaisesRegex(WorkflowError, "source_network_disabled"):
                        collect_sources(self.store, [self.spec], reader, self.cfg, now=NOW,
                                        allow_network=call_on)
                    dns.assert_not_called()

    def test_public_collection_preserves_false_simulation_and_unverified_sources(self):
        reader = PublicHTTPSReader(["example.com"], allow_network=True)
        data = wire(self.feed(), headers=[("Content-Type", "application/rss+xml")])
        with memory_server(data):
            report = collect_sources(self.store, [self.spec], reader, self.cfg, now=NOW, allow_network=True)
        self.assertFalse(report["simulation"])
        self.assertEqual((report["network_calls"], report["dns_lookups"]), (1, 1))
        topic = select_topic(self.store, self.cfg)
        self.assertFalse(topic["verified"])
        self.assertFalse(topic["simulation"])
        self.assertTrue(topic["primary"])
        self.assertEqual(topic["evidence_status"], "needs_original_document")
        self.assertEqual(self.cfg["mode"], "mock")
        self.assertFalse(self.cfg["upload_enabled"])

    def test_source_spec_cannot_expand_global_or_reader_allowlist(self):
        reader = PublicHTTPSReader(["example.com"], allow_network=True)
        self.spec.update(url="https://other.example.org/feed", allowed_domains=["other.example.org"])
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            result = collect_sources(self.store, [self.spec], reader, self.cfg, now=NOW, allow_network=True)
        dns.assert_not_called()
        self.assertFalse(result["simulation"])
        self.assertEqual(result["network_calls"], 0)
        self.assertEqual(result["sources"][0]["reason"], "invalid_source_url")

    def test_global_allowlist_also_covers_article_and_upstream_original_urls(self):
        self.spec["allowed_domains"].append("other.example.org")
        reader = PublicHTTPSReader(["example.com", "other.example.org"], allow_network=True)
        data = wire(self.feed("https://other.example.org/story"),
                    headers=[("Content-Type", "application/rss+xml")])
        with memory_server(data):
            result = collect_sources(self.store, [self.spec], reader, self.cfg, now=NOW, allow_network=True)
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["rejected_items"], 1)

    def test_report_uses_request_counter_deltas_and_stays_real_after_dns_rejection(self):
        reader = PublicHTTPSReader(["example.com"], allow_network=True)
        with memory_server(wire()):
            reader.read(URL)
        with memory_server(wire(), addresses=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                                              "", ("127.0.0.1", 443))]):
            report = collect_sources(self.store, [self.spec], reader, self.cfg, now=NOW, allow_network=True)
        self.assertFalse(report["simulation"])
        self.assertEqual(report["network_calls"], 0)
        self.assertEqual(report["dns_lookups"], 1)
        self.assertEqual(reader.network_calls, 1)

    def test_public_enrichment_uses_two_allowlists_and_does_not_verify(self):
        reader = PublicHTTPSReader(["example.com"], allow_network=True)
        topic = {"url": "https://example.com/story", "title": "A documented update",
                 "source_id": self.spec["id"]}
        with memory_server(wire(b"<p>Documented source text.</p>",
                                headers=[("Content-Type", "text/html; charset=utf-8")])):
            evidence = enrich_topic(topic, self.spec, reader, now=NOW, allow_network=True)
        self.assertFalse(evidence["simulation"])
        self.assertFalse(evidence["verified"])
        self.assertIsNone(evidence["published_at"])
        self.assertEqual(evidence["network_calls"], 1)
        self.assertEqual(evidence["excerpt"], "Documented source text.")
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            with self.assertRaisesRegex(WorkflowError, "source_network_disabled"):
                enrich_topic(topic, self.spec, reader, now=NOW)
            with self.assertRaises(WorkflowError):
                enrich_topic({**topic, "url": "https://other.example.org/a"}, self.spec,
                             reader, now=NOW, allow_network=True)
            dns.assert_not_called()

    def test_mock_stays_mock_even_when_the_network_flag_is_supplied(self):
        transport = fixture_transport()
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            report = collect_sources(self.store, load_fixture_sources(), transport, self.cfg,
                                     now=NOW, allow_network=True)
        dns.assert_not_called()
        self.assertTrue(report["simulation"])
        self.assertEqual(report["network_calls"], 0)
        self.assertIsInstance(transport, MockSourceTransport)


if __name__ == "__main__":
    unittest.main()
