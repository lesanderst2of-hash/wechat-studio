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
from wechat_studio.daily_drafts import _safe, dispatch_alert, run_daily_drafts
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

    def test_dispatch_alert_rejects_malformed_commands(self):
        alert = self.root / "alert.json"
        alert.write_text("{}\n", encoding="utf-8")
        self.assertEqual(dispatch_alert(None, alert), {"dispatched": False})
        self.assertEqual(dispatch_alert("", alert), {"dispatched": False})
        for command in ("echo hi", 123, [""], ["ok", ""], ["ok\nbad"],
                        ["ok\x00bad"], ["/bin/true", "line\rbreak"]):
            with self.subTest(command=command):
                with self.assertRaisesRegex(WorkflowError, "invalid_alert_command"):
                    dispatch_alert(command, alert)

    def test_dispatch_alert_reports_launch_failure_and_exit_code(self):
        alert = self.root / "alert.json"
        alert.write_text("{}\n", encoding="utf-8")
        missing = dispatch_alert(["/nonexistent/wechat-studio-hook"], alert)
        self.assertEqual(missing, {"dispatched": True, "returncode": None})
        failed = dispatch_alert(
            [sys.executable, "-c", "import sys; sys.exit(3)"], alert)
        self.assertEqual(failed, {"dispatched": True, "returncode": 3})
        with patch("wechat_studio.daily_drafts.subprocess.run",
                   side_effect=OSError("no exec")) as run:
            self.assertEqual(dispatch_alert(["/bin/true"], alert),
                             {"dispatched": True, "returncode": None})
        argv = run.call_args.args[0]
        self.assertEqual(argv[-1], str(alert))
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_safe_redacts_credential_like_payloads_to_counts_only(self):
        clean = {"day": "2026-10-19", "uploaded_count": 1, "failed": []}
        self.assertIs(_safe(clean), clean)
        dirty = {"day": "2026-10-19", "requested": 2, "uploaded_count": 1,
                 "simulation": True,
                 "uploaded": [{"url": "https://example.com/x?password=fake-value"}],
                 "failed": [{"url": "https://example.com/y", "reason": "boom"}]}
        redacted = _safe(dirty)
        self.assertTrue(redacted["redacted"])
        self.assertEqual(redacted["failed_count"], 1)
        self.assertEqual(redacted["publications"], 0)
        self.assertNotIn("fake-value", json.dumps(redacted))
        self.assertNotIn("example.com", json.dumps(redacted))

    def test_symlinked_daily_outputs_are_refused_without_touching_targets(self):
        work = Workflow(self.root / "closed.sqlite3", config(), clock=lambda: NOW)
        self.addCleanup(work.close)
        for name in ("daily.log", "daily-result.json", "daily-alert.json"):
            with self.subTest(name=name):
                out = self.root / f"out-{name}"
                out.mkdir()
                target = self.root / f"target-{name}"
                target.write_text("keep-me\n", encoding="utf-8")
                (out / name).symlink_to(target)
                with self.assertRaisesRegex(WorkflowError, "symlink_output"):
                    run_daily_drafts(work, None, output_dir=out, count=1,
                                     offline_writer=True)
                self.assertEqual(target.read_text(encoding="utf-8"), "keep-me\n")
                self.assertFalse((out / "daily-result.json").is_file()
                                 and not (out / "daily-result.json").is_symlink())

    def test_invalid_daily_counts_are_refused_before_any_drafting(self):
        work = self.work()
        for count in (0, 21, True, "3", 1.5):
            with self.subTest(count=count):
                with self.assertRaisesRegex(WorkflowError, "invalid_daily_count"):
                    run_daily_drafts(work, leads(1), output_dir=self.root / "out",
                                     count=count, offline_writer=True)
        self.assertEqual(work.store.all(), [])
        capped = self.work(day=1, daily_candidate_limit=0)
        result = run_daily_drafts(capped, leads(1), output_dir=self.root / "capped",
                                  offline_writer=True)
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["failed"][0]["reason"], "daily_candidate_limit")
        self.assertEqual(result["uploaded_count"], 0)

    def test_uncitable_rows_are_skipped_and_the_batch_still_lands(self):
        # Regression: an excerpt that only fails after whitespace
        # normalization used to pass ranking and abort the whole batch in
        # cite_lead, so no result/alert/log was written at all.
        spaced = {"source": "zhihu", "title": "双空格摘要怎么处理",
                  "url": "https://www.zhihu.com/question/910777",
                  "excerpt": "词  " * 40, "author": "测试作者"}
        report = leads(1)
        report["items"] = [spaced, *report["items"]]
        work = self.work()
        result = run_daily_drafts(work, report, output_dir=self.root / "batch",
                                  count=2, offline_writer=True)
        self.assertEqual(result["uploaded_count"], 1, result)
        self.assertEqual(result["failed"], [])
        self.assertIn("lead_excerpt_too_short",
                      [item.get("reason") for item in result["skipped"]])
        self.assertTrue((self.root / "batch" / "daily-result.json").is_file())
        self.assertTrue((self.root / "batch" / "daily-alert.json").is_file())
        self.assertTrue((self.root / "batch" / "daily.log").is_file())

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

    def test_cli_connection_without_responses_is_refused(self):
        # Regression: daily-drafts silently ignored --connection given
        # without --responses, unlike chain/compose/revise.
        report_path = self.root / "report.json"
        report_path.write_text(json.dumps(leads(1)), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--state", str(self.root / "daily.sqlite3"), "daily-drafts",
                         "--from-report", str(report_path), "--offline-writer",
                         "--connection", str(self.root / "unused-profile.json"),
                         "--output", str(self.root / "batch")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"],
                         "mock_model_responses_required")
        self.assertFalse((self.root / "batch").exists())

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
