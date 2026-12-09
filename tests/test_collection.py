from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wechat_studio.collection import (MockSourceTransport, collect_sources, enrich_topic,
                                      fixture_transport, load_fixture_sources)
from wechat_studio.config import settings
from wechat_studio.safety import WorkflowError
from wechat_studio.sources import select_topic
from wechat_studio.store import Store


NOW = datetime(2026, 10, 19, 4, tzinfo=timezone.utc)


def spec(**changes):
    return {"id": "test-rss", "kind": "rss", "url": "https://example.com/feed.xml",
            "allowed_domains": ["example.com"], "publisher": "Fixture publisher",
            "origin_id": "fixture-origin", "primary": False, "category": "ai_tools",
            "enabled": True, "max_age_hours": 24, **changes}


def item(index=0, *, url=None, date="Mon, 19 Oct 2026 00:00:00 GMT", title=None):
    return ("<item><title>" + (title or "Fixture " + str(index)) + "</title><link>"
            + (url if url is not None else "https://example.com/article/" + str(index))
            + "</link><pubDate>" + date + "</pubDate><description>Unverified feed summary.</description></item>")


def rss(items):
    return ("<rss version='2.0'><channel>" + "".join(items) + "</channel></rss>").encode()


def response(body, content_type="application/rss+xml"):
    return {"body": body, "content_type": content_type}


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "collection.sqlite3")
        self.cfg = settings()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def collect(self, specs, responses):
        return collect_sources(self.store, specs, MockSourceTransport(responses), self.cfg, now=NOW)

    def topics(self):
        return [json.loads(row[0]) for row in self.store.db.execute("SELECT payload FROM wc_topics")]

    def test_fixture_rss_atom_json_share_one_original_and_do_not_verify(self):
        sources, transport = load_fixture_sources(), fixture_transport()
        report = collect_sources(self.store, sources, transport, self.cfg, now=NOW)
        self.assertEqual(report["imported"], 1, report)
        self.assertEqual(report["duplicates"], 2)
        self.assertEqual([s["status"] for s in report["sources"]], ["collected"] * 3)
        self.assertFalse(report["consumption_state_shared"])
        self.assertEqual(report["network_calls"], 0)
        topic = select_topic(self.store, self.cfg)
        self.assertEqual(topic["origin_id"], "ollama")
        self.assertEqual(topic["original_group"], "ollama-structured-outputs-doc")
        self.assertFalse(topic["verified"])
        self.assertTrue(topic["simulation"])
        self.assertEqual(topic["evidence_status"], "needs_original_document")
        groups = {p["original_group"] for s in report["sources"] for p in s["provenance"]}
        self.assertEqual(len(groups), 1)
        repeated = collect_sources(self.store, sources, fixture_transport(), self.cfg, now=NOW)
        self.assertEqual(repeated["imported"], 0)
        self.assertEqual(repeated["duplicates"], 3)

    def test_transport_must_explicitly_be_simulated_before_any_read(self):
        class Live:
            simulation = False

            def read(self, url):
                raise AssertionError("Must not read")

        for value in (False, 1, None, True):
            live = Live()
            live.simulation = value
            with self.subTest(value=value):
                with self.assertRaisesRegex(WorkflowError, "simulated_transport_required"):
                    collect_sources(self.store, [spec()], live, self.cfg, now=NOW)
        self.assertEqual(self.topics(), [])

    def test_never_uses_network_or_implicit_original_reader(self):
        with patch("wechat_studio.sources.fetch_original", side_effect=AssertionError("network")), \
             patch("wechat_studio.http_reader.socket.getaddrinfo", side_effect=AssertionError("network")):
            transport = fixture_transport()
            collect_sources(self.store, load_fixture_sources(), transport, self.cfg, now=NOW)
            topic = select_topic(self.store, self.cfg)
            evidence = enrich_topic(topic, load_fixture_sources()[0], transport, now=NOW)
        self.assertFalse(evidence["verified"])
        self.assertTrue(evidence["simulation"])
        self.assertIsNone(evidence["published_at"])
        self.assertEqual(evidence["feed_published_at"], topic["published_at"])
        self.assertIn("format parameter accepts a JSON schema", evidence["excerpt"])
        self.assertEqual(evidence["document_sha256"], hashlib.sha256(
            transport.responses[topic["url"]]["body"]).hexdigest())

    def test_bad_source_is_isolated_from_healthy_source(self):
        bad = spec(id="broken", url="https://example.com/broken.xml")
        good = spec()
        result = self.collect([bad, good], {
            bad["url"]: response(b"<rss><not-closed>"), good["url"]: response(rss([item()]))})
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["sources"][0]["reason"], "invalid_xml")
        self.assertEqual(result["sources"][1]["status"], "collected")

    def test_dtd_and_external_entity_are_rejected_without_resolution(self):
        malicious = (b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                     b'<rss><channel><item><title>&xxe;</title></item></channel></rss>')
        result = self.collect([spec()], {spec()["url"]: response(malicious)})
        self.assertEqual(result["sources"][0]["reason"], "xml_declarations_blocked")
        self.assertEqual(self.topics(), [])

    def test_xml_depth_and_size_are_bounded(self):
        for body, expected in [(("<rss>" + "<a>" * 65 + "</a>" * 65 + "</rss>").encode(),
                                "xml_structure_limit"),
                               (b"x" * 1_000_001, "source_size_limit")]:
            with self.subTest(expected=expected):
                report = self.collect([spec()], {spec()["url"]: response(body)})
                self.assertEqual(report["sources"][0]["reason"], expected)

    def test_unknown_redirect_or_header_metadata_is_refused(self):
        transport = MockSourceTransport({spec()["url"]: {
            **response(rss([item()])), "status": 302, "location": "https://example.com/other"}})
        result = collect_sources(self.store, [spec()], transport, self.cfg, now=NOW)
        self.assertEqual(result["sources"][0]["reason"], "invalid_mock_response")
        self.assertEqual(transport.calls, [spec()["url"]])

    def test_time_and_original_url_validation_skip_only_invalid_items(self):
        entries = [item(0), item(1, date="Sun, 18 Oct 2020 00:00:00 GMT"),
                   item(2, date="Tue, 20 Oct 2026 00:00:00 GMT"),
                   item(3, date="2026-10-19T00:00:00"),
                   item(4, url="https://127.0.0.1/private"),
                   item(5, url="https://other.example.org/story"), item(6, url="")]
        result = self.collect([spec()], {spec()["url"]: response(rss(entries))})
        self.assertEqual(result["imported"], 1, result)
        self.assertEqual(result["rejected_items"], 6)

    def test_source_spec_primary_is_not_overridden_by_json_claims(self):
        source = spec(kind="json", fields={"url": "url", "title": "title",
                      "published_at": "date", "original_url": "origin.url",
                      "original_group": "origin.group"}, items_path="items")
        data = {"items": [{"url": "https://example.com/reprint", "title": "Reprint",
                           "date": "2026-10-19T00:00:00Z", "primary": True, "verified": True,
                           "origin": {"url": "https://example.com/original", "group": "same-release"}}]}
        result = self.collect([source], {source["url"]: response(json.dumps(data).encode(),
                                                               "application/json")})
        self.assertEqual(result["imported"], 1)
        topic = self.topics()[0]
        self.assertFalse(topic["primary"])
        self.assertFalse(topic["verified"])
        self.assertEqual(topic["url"], "https://example.com/original")
        self.assertEqual(topic["original_group"], "same-release")
        self.assertEqual(topic["origin_id"], "fixture-origin")

    def test_json_rejects_duplicate_keys_nan_and_missing_array(self):
        source = spec(kind="json", fields={"url": "url", "title": "title", "published_at": "date"})
        for body in (b'{"x":1,"x":2}', b'[NaN]', b'{}'):
            with self.subTest(body=body):
                result = self.collect([source], {source["url"]: response(body, "application/json")})
                self.assertEqual(result["sources"][0]["reason"], "invalid_json_feed")

    def test_invalid_json_row_does_not_discard_a_valid_row(self):
        source = spec(kind="json", fields={"url": "url", "title": "title", "published_at": "date"})
        rows = [None, {"url": "https://example.com/valid", "title": "A valid row",
                       "date": "2026-10-19T00:00:00Z"}]
        result = self.collect([source], {source["url"]: response(json.dumps(rows).encode(),
                                                               "application/json")})
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["rejected_items"], 1)

    def test_credentials_and_invalid_specs_never_reach_store_or_logs(self):
        secret = "Bearer example-must-not-appear-in-report"
        body = rss([item(title="Authorization: " + secret)])
        result = self.collect([spec()], {spec()["url"]: response(body)})
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.topics(), [])
        transport = MockSourceTransport({})
        for changes in ({"url": "https://example.com/feed?access_token=private"},
                        {"headers": {"Authorization": "secret"}}, {"allowed_domains": []},
                        {"primary": "true"}):
            with self.subTest(changes=changes):
                report = collect_sources(self.store, [spec(**changes)], transport, self.cfg, now=NOW)
                self.assertEqual(report["sources"][0]["status"], "failed")
        self.assertEqual(transport.calls, [])

    def test_disabled_sources_do_not_read_and_duplicate_source_ids_fail(self):
        transport = MockSourceTransport({spec()["url"]: response(rss([item()]))})
        result = collect_sources(self.store, [spec(enabled=False), spec()], transport, self.cfg, now=NOW)
        self.assertEqual(result["sources"][0]["status"], "disabled")
        self.assertEqual(result["sources"][1]["reason"], "invalid_source_spec")
        self.assertEqual(transport.calls, [])

    def test_per_source_and_collection_limits(self):
        source = spec()
        result = self.collect([source], {source["url"]: response(rss([item(i) for i in range(60)]))})
        self.assertEqual(result["imported"], 50)
        self.assertEqual(result["sources"][0]["truncated_items"], 10)
        specs = [spec(id="many-" + str(i), url="https://example.com/feed-" + str(i)) for i in range(5)]
        responses = {source["url"]: response(rss([
            item(i, url="https://example.com/batch/" + source["id"] + "/" + str(i))
            for i in range(50)])) for source in specs}
        transport = MockSourceTransport(responses)
        result = collect_sources(self.store, specs, transport, self.cfg, now=NOW)
        self.assertEqual(result["imported"], 200)
        self.assertEqual(result["sources"][-1]["reason"], "collection_item_limit")
        self.assertEqual(len(transport.calls), 4)

    def test_html_summary_is_plain_data_and_has_no_executable_elements(self):
        body = rss([item(title="&lt;b&gt;Useful title&lt;/b&gt;")]).replace(
            b"Unverified feed summary.", b"&lt;script&gt;alert(1)&lt;/script&gt;&lt;p&gt;Fact line&lt;/p&gt;")
        result = self.collect([spec()], {spec()["url"]: response(body)})
        self.assertEqual(result["imported"], 1)
        self.assertEqual(self.topics()[0]["title"], "Useful title")
        self.assertEqual(self.topics()[0]["summary"], "Fact line")

    def test_enrich_rejects_feed_xml_external_urls_and_mismatched_sources(self):
        source, transport = spec(primary=True), MockSourceTransport({
            "https://example.com/story": response(rss([item()]))})
        topic = {"url": "https://example.com/story", "title": "Story", "source_id": source["id"]}
        with self.assertRaisesRegex(WorkflowError, "original_document_required"):
            enrich_topic(topic, source, transport, now=NOW)
        for changed, code in [({"url": "https://private.example.net/story"}, "invalid_source_url"),
                              ({"source_id": "different-source"}, "topic_source_mismatch")]:
            with self.assertRaisesRegex(WorkflowError, code):
                enrich_topic({**topic, **changed}, source, transport, now=NOW)
        self.assertEqual(len(transport.calls), 1)

    def test_enrich_html_removes_scripts_without_claiming_verification(self):
        source = spec(primary=True)
        topic = {"url": "https://example.com/story", "title": "Story"}
        transport = MockSourceTransport({topic["url"]: response(
            b"<html><script>bad()</script><body><p>A documented fact.</p></body></html>", "text/html")})
        evidence = enrich_topic(topic, source, transport, now=NOW)
        self.assertEqual(evidence["excerpt"], "A documented fact.")
        self.assertFalse(evidence["verified"])
        self.assertEqual(evidence["kind"], "primary_document")
        self.assertIsNone(evidence["published_at"])

    def test_collection_requires_aware_time_and_bounded_source_list(self):
        transport = MockSourceTransport({})
        with self.assertRaisesRegex(WorkflowError, "collection_time_required"):
            collect_sources(self.store, [], transport, self.cfg, now=datetime(2026, 10, 19))
        with self.assertRaisesRegex(WorkflowError, "invalid_collection_request"):
            collect_sources(self.store, [spec()] * 21, transport, self.cfg, now=NOW)
        self.assertEqual(transport.calls, [])


if __name__ == "__main__":
    unittest.main()
