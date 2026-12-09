"""Five offline drafts, dedup, retry, and the draft-only approval policy. No live calls."""

import io
import json
import os
import sys
from datetime import timedelta
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config
from wechat_studio.chain import _placeholder_cover_bytes
from wechat_studio.cli import main, parser
from wechat_studio.cover_art import render_title_cover
from wechat_studio.daily_drafts import dispatch_alert, run_daily_drafts
from wechat_studio.editorial import _validate_png
from wechat_studio.safety import WorkflowError
from wechat_studio.store import Store
from wechat_studio.studio_flow import approve_for_draft_only
from wechat_studio.workflow import Workflow


ROOT = Path(__file__).resolve().parents[1]
EXCERPT = "平台返回的摘要只说明讨论已经出现，不能代替打开原文核对时间、作者和完整表述。" * 3
TITLES = ("容貌焦虑怎么看", "情商摘要怎么核对", "赚钱讨论不能当结论",
         "以小搏大先看原文", "美妆介绍只保留原句")
SOURCES = ("zhihu", "wechat", "xiaohongshu", "zhihu", "wechat")
URLS = (
    "https://www.zhihu.com/question/910001",
    "https://mp.weixin.qq.com/s/draft-sample-910002",
    "https://www.xiaohongshu.com/explore/910003",
    "https://www.zhihu.com/question/910004",
    "https://mp.weixin.qq.com/s/draft-sample-910005",
)


def leads(n=5, extra=None):
    items = []
    for index in range(n):
        items.append({"key": str(index), "source": SOURCES[index], "provider": "tikhub",
                      "source_id": str(910001 + index), "title": TITLES[index], "url": URLS[index],
                      "author": "测试作者", "excerpt": EXCERPT, "published_at_raw": None,
                      "fetched_at": NOW.isoformat(), "rights_status": "unknown", "verified": False,
                      "primary": False, "review_status": "pending",
                      "untrusted_source_content": True})
    if extra:
        items.extend(extra)
    return {"mode": "live", "provider": "tikhub", "keyword": "人工智能",
            "items": items, "results": []}


class DailyDraftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def work(self, *, day=0, **updates):
        clock = lambda: NOW + timedelta(days=day)  # noqa: E731
        cfg = config(draft_only_auto_approve=True, **updates)
        work = Workflow(self.root / f"state-{day}.sqlite3", cfg, clock=clock)
        self.addCleanup(work.close)
        return work

    def test_title_cover_is_a_real_png_and_not_the_solid_placeholder(self):
        first = render_title_cover(TITLES[0])
        second = render_title_cover(TITLES[1])
        _validate_png(first)
        self.assertNotEqual(first, _placeholder_cover_bytes())
        self.assertNotEqual(first, second)
        self.assertGreater(len(first), len(_placeholder_cover_bytes()))

    def test_missing_font_is_an_explicit_error(self):
        with patch("wechat_studio.cover_art._FONT_CANDIDATES", ()), \
                patch.dict(os.environ, {"WECHAT_STUDIO_FONT": ""}, clear=False):
            with self.assertRaisesRegex(WorkflowError, "cover_font_unavailable"):
                render_title_cover("标题")

    def test_policy_off_writes_an_alert_and_does_not_draft(self):
        work = Workflow(self.root / "closed.sqlite3", config(), clock=lambda: NOW)
        self.addCleanup(work.close)
        result = run_daily_drafts(work, None, output_dir=self.root / "out", count=5,
                                  offline_writer=True)
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["failed"][0]["reason"], "draft_only_auto_approve_required")
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["mass_sends"], 0)
        self.assertEqual(work.store.all(), [])
        self.assertTrue((self.root / "out" / "daily-alert.json").is_file())

    def test_failed_rule_review_is_not_auto_approved(self):
        work = self.work()
        with self.assertRaisesRegex(WorkflowError, "quality_gate"):
            approve_for_draft_only(work, {"id": "wx-1", "state": "review_failed",
                                          "reason": "quality_gate"})

    def test_relative_alert_command_is_rejected(self):
        with self.assertRaisesRegex(WorkflowError, "invalid_config"):
            from wechat_studio.config import settings
            settings(overrides={"alert_command": ["python3", "hook.py"]})

    def test_retry_then_cross_day_dedup(self):
        calls = []
        original = Workflow.upload

        def flaky(self, aid, *, confirmed=False):
            calls.append(aid)
            if len(calls) == 1:
                return self.store.change(aid, "upload_failed", expected="approved",
                                         reason="upload_failed")
            return original(self, aid, confirmed=confirmed)

        work = self.work()
        with patch.object(Workflow, "upload", flaky):
            result = run_daily_drafts(work, leads(1), output_dir=self.root / "one",
                                      count=1, offline_writer=True)
        self.assertEqual(result["uploaded_count"], 1, result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["mass_sends"], 0)
        self.assertEqual(result["release"], "disabled")
        self.assertGreaterEqual(len(calls), 2)
        self.assertRegex(result["uploaded"][0]["media_id"], r"mock-draft-[a-f0-9]{32}")
        later = Workflow(work.store.path, config(draft_only_auto_approve=True),
                         clock=lambda: NOW + timedelta(days=1))
        self.addCleanup(later.close)
        again = run_daily_drafts(later, leads(1), output_dir=self.root / "next",
                                 count=1, offline_writer=True)
        self.assertEqual(again["uploaded_count"], 0)
        self.assertEqual(again["failed"], [])
        self.assertIn("topic_already_used", [item["reason"] for item in again["skipped"]])
        self.assertEqual(later.store.db.execute("SELECT count(*) FROM wc_topic_uses").fetchone()[0], 1)
        self.assertEqual(later.status()["actual_publications"], 0)
        self.assertEqual(later.status()["actual_mass_sends"], 0)

    def test_shortfall_runs_the_alert_hook_without_a_shell(self):
        marker = self.root / "seen.txt"
        hook = self.root / "hook.py"
        hook.write_text(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(pathlib.Path(sys.argv[2]).read_text())\n",
            encoding="utf-8")
        alert = self.root / "alert.json"
        alert.write_text('{"publications": 0}\n', encoding="utf-8")
        seen = dispatch_alert([sys.executable, str(hook), str(marker)], alert)
        self.assertEqual(seen["returncode"], 0)
        self.assertIn("publications", marker.read_text(encoding="utf-8"))
        self.assertFalse(dispatch_alert(None, alert)["dispatched"])
        work = self.work(alert_command=[sys.executable, str(hook), str(self.root / "batch-seen.txt")])
        result = run_daily_drafts(work, leads(1), output_dir=self.root / "short",
                                  count=2, offline_writer=True)
        self.assertEqual(result["uploaded_count"], 1, result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["alert_dispatch"]["returncode"], 0)
        self.assertIn("uploaded_count", (self.root / "batch-seen.txt").read_text(encoding="utf-8"))

    def test_cli_uploads_five_offline_drafts_and_skips_them_the_next_run(self):
        report = leads(5, extra=[{
            "source": "wechat", "title": "太短", "url": "https://mp.weixin.qq.com/s/too-short",
            "excerpt": "太短", "author": "测试作者"}, {
            "source": "zhihu", "title": "人工智能资料怎么读",
            "url": "https://www.zhihu.com/question/910099", "excerpt": EXCERPT,
            "author": "测试作者"}])
        report_path = self.root / "report.json"
        report_path.write_text(json.dumps(report), encoding="utf-8")
        shipped = json.loads((ROOT / "config" / "wechat.json").read_text(encoding="utf-8"))
        shipped["draft_only_auto_approve"] = True
        config_path = self.root / "wechat.json"
        config_path.write_text(json.dumps(shipped), encoding="utf-8")
        state = self.root / "daily.sqlite3"
        output = self.root / "batch"
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--config", str(config_path), "--state", str(state), "daily-drafts",
                         "--from-report", str(report_path), "--offline-writer", "--count", "5",
                         "--output", str(output)])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "draft_uploaded")
        self.assertEqual(result["writer"], "offline_template")
        self.assertEqual(result["uploaded_count"], 5)
        self.assertEqual(result["failed"], [])
        self.assertIn("outside_topic_direction", [item.get("reason") for item in result["skipped"]])
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["mass_sends"], 0)
        self.assertEqual(result["release"], "disabled")
        self.assertEqual(len({item["media_id"] for item in result["uploaded"]}), 5)
        for item in result["uploaded"]:
            self.assertTrue(item["simulation"])
            self.assertRegex(item["media_id"], r"mock-draft-[a-f0-9]{32}")
        self.assertTrue((output / "daily-result.json").is_file())
        self.assertTrue((output / "daily.log").is_file())
        self.assertFalse((output / "daily-alert.json").exists())
        solid = _placeholder_cover_bytes()
        covers = list(output.rglob("cover.png"))
        self.assertEqual(len(covers), 5)
        self.assertTrue(all(path.read_bytes() != solid for path in covers))
        store = Store(state)
        self.addCleanup(store.close)
        rows = store.all()
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertEqual(row["state"], "draft_uploaded")
            self.assertIn(row["article"]["title"], TITLES)
            self.assertNotIn("不能直接当事实", row["article"]["title"])
            self.assertLessEqual(len(row["article"]["title"]), 32)
            self.assertEqual(row["approval"]["reviewer"], "草稿箱自动审核")
            self.assertTrue(row["approval"]["manual_ack"])
            self.assertTrue(all(row["approval"]["checklist"].values()))
            self.assertNotIn("freepublish", json.dumps(row["receipt"]))
        self.assertEqual(store.db.execute("SELECT count(*) FROM wc_topic_uses").fetchone()[0], 5)
        again = io.StringIO()
        with redirect_stdout(again):
            second = main(["--config", str(config_path), "--state", str(state), "daily-drafts",
                           "--from-report", str(report_path), "--offline-writer", "--count", "5",
                           "--output", str(self.root / "batch-2")])
        skipped = json.loads(again.getvalue())
        self.assertEqual(second, 0, skipped)
        self.assertEqual(skipped["uploaded_count"], 0)
        self.assertEqual(skipped["publications"], 0)
        self.assertTrue(skipped["alert"])
        self.assertGreaterEqual(
            sum(1 for item in skipped["skipped"] if item.get("reason") == "topic_already_used"), 5)

    def test_daily_command_has_no_publish_switch(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser().parse_args(["daily-drafts", "--release"])
            with self.assertRaises(SystemExit):
                parser().parse_args(["publish"])
        text = (ROOT / "wechat_studio" / "daily_drafts.py").read_text(encoding="utf-8")
        self.assertNotIn("freepublish", text)
        self.assertNotIn("mass/send", text)


if __name__ == "__main__":
    unittest.main()
