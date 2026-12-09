"""Just One discovery results enter the topic pool as unverified leads only."""

import json
import tempfile
import unittest
from pathlib import Path

from wechat_studio.config import settings
from wechat_studio.discovery import import_discovery_results
from wechat_studio.safety import WorkflowError
from wechat_studio.sources import select_topic
from wechat_studio.store import Store


def item(source, url, title="一篇讲结构化输出的文章", **overrides):
    base = {"key": "k-" + source, "source": source, "provider": "justoneapi",
            "source_id": "s1", "title": title, "url": url, "author": "某作者",
            "excerpt": "摘要文字", "published_at_raw": "2026-10-20 08:00",
            "fetched_at": "2026-10-26T08:00:00+00:00", "rights_status": "unknown",
            "verified": False, "primary": False, "review_status": "pending",
            "untrusted_source_content": True}
    base.update(overrides)
    return base


def report(*results):
    return {"mode": "live", "provider": "justoneapi", "keyword": "结构化输出",
            "ingestion_status": "discovery_only", "results": list(results),
            "items": [i for r in results for i in r.get("normalization", {}).get("items", [])]}


def source_result(source, items, ok=True):
    result = {"source": source, "ok": ok, "fetched_at": "2026-10-26T08:00:00+00:00"}
    if ok:
        result["normalization"] = {"status": "best_effort", "items": items,
                                    "skipped": 0, "duplicates": 0}
    else:
        result["error"] = {"kind": "provider_error"}
    return result


class DiscoveryImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "discovery.sqlite3")
        self.cfg = settings()

    def tearDown(self):
        self.temp.cleanup()

    def test_three_platforms_land_as_unverified_topics(self):
        result = import_discovery_results(self.store, report(
            source_result("wechat", [item("wechat", "https://mp.weixin.qq.com/s/abc")]),
            source_result("zhihu", [item("zhihu", "https://www.zhihu.com/question/1/answer/2")]),
            source_result("xiaohongshu", [item("xiaohongshu", "https://www.xiaohongshu.com/explore/n1")]),
        ), self.cfg)
        self.assertEqual(result["imported"], 3)
        self.assertEqual(result["received"], 3)
        self.assertFalse(result["verified"])
        self.assertEqual(result["evidence_status"], "needs_original_document")
        rows = self.store.db.execute("SELECT payload FROM wc_topics").fetchall()
        self.assertEqual(len(rows), 3)
        for (payload,) in rows:
            topic = json.loads(payload)
            self.assertFalse(topic["verified"])
            self.assertEqual(topic["evidence_status"], "needs_original_document")
            self.assertFalse(topic["primary"])
            # The provider's raw time text must not become a verified date.
            self.assertIsNone(topic["published_at"])
            self.assertTrue(topic["origin_id"].startswith("justoneapi:"))
        proposed = select_topic(self.store, self.cfg)
        self.assertIsNotNone(proposed)
        self.assertIn(proposed["url"], {"https://mp.weixin.qq.com/s/abc",
                                        "https://www.zhihu.com/question/1/answer/2",
                                        "https://www.xiaohongshu.com/explore/n1"})

    def test_items_without_usable_url_are_counted_and_skipped(self):
        result = import_discovery_results(self.store, report(
            source_result("wechat", [
                item("wechat", None),
                item("wechat", "http://mp.weixin.qq.com/s/insecure"),
                item("wechat", "https://mp.weixin.qq.com/s/ok"),
            ])), self.cfg)
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["skipped_no_url"], 2)
        self.assertEqual(result["per_source"]["wechat"]["received"], 3)

    def test_reimport_is_idempotent_and_cross_platform_duplicates_collapse(self):
        packet = report(source_result("wechat", [item("wechat", "https://mp.weixin.qq.com/s/dup")]),
                          source_result("zhihu", [item("zhihu", "https://mp.weixin.qq.com/s/dup")]))
        first = import_discovery_results(self.store, packet, self.cfg)
        second = import_discovery_results(self.store, packet, self.cfg)
        self.assertEqual(first["imported"], 1)
        self.assertEqual(first["duplicates_ignored"], 1)
        self.assertEqual(second["imported"], 0)

    def test_failed_source_is_reported_not_imported(self):
        result = import_discovery_results(self.store, report(
            source_result("zhihu", [], ok=False),
            source_result("wechat", [item("wechat", "https://mp.weixin.qq.com/s/abc")]),
        ), self.cfg)
        self.assertEqual(result["imported"], 1)
        self.assertTrue(result["per_source"]["zhihu"]["failed"])

    def test_dry_run_and_foreign_reports_are_refused(self):
        for bad in ({"mode": "dry_run", "provider": "justoneapi", "results": []},
                    {"mode": "live", "provider": "other", "results": []},
                    {"mode": "live", "provider": "justoneapi", "results": []},
                    {"mode": "live", "provider": "justoneapi",
                     "results": [{"source": "douyin", "ok": True, "normalization": {"items": []}}]},
                    "not-a-dict"):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    WorkflowError, "discovery_report_invalid"):
                import_discovery_results(self.store, bad, self.cfg)


if __name__ == "__main__":
    unittest.main()
