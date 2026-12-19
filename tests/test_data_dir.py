"""WECHAT_STUDIO_DATA relocates defaults and leaves explicit paths alone."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wechat_studio.cli import parser
from wechat_studio.paths import relocated
from wechat_studio.safety import WorkflowError

ROOT = Path(__file__).resolve().parents[1]


class DataDirTests(unittest.TestCase):
    def test_unset_keeps_historical_relative_defaults(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WECHAT_STUDIO_DATA", None)
            demo = parser().parse_args(["demo"])
            status = parser().parse_args(["status"])
        self.assertEqual(status.state, "state/wechat.sqlite3")
        self.assertEqual(demo.state, "state/wechat.sqlite3")
        self.assertEqual(demo.output, "reports/demo")
        self.assertEqual(relocated("reports/previews"), "reports/previews")

    def test_blank_value_matches_unset(self):
        with patch.dict(os.environ, {"WECHAT_STUDIO_DATA": "  "}):
            args = parser().parse_args(["pipeline-demo"])
        self.assertEqual(args.state, "state/wechat.sqlite3")
        self.assertEqual(args.output, "reports/pipeline-demo")

    def test_data_dir_prefixes_state_and_report_defaults(self):
        with patch.dict(os.environ, {"WECHAT_STUDIO_DATA": "/var/lib/wechat-studio"}):
            demo = parser().parse_args(["demo"])
            chain = parser().parse_args(["chain", "--from-report", "report.json"])
            flow = parser().parse_args(["flow"])
            revised = parser().parse_args(["revise", "--input", "in.json"])
        self.assertEqual(demo.state, "/var/lib/wechat-studio/state/wechat.sqlite3")
        self.assertEqual(demo.output, "/var/lib/wechat-studio/reports/demo")
        self.assertEqual(chain.output, "/var/lib/wechat-studio/reports/chain")
        self.assertEqual(flow.output, "/var/lib/wechat-studio/reports/flow")
        self.assertEqual(revised.output, "/var/lib/wechat-studio/reports/revised")

    def test_flow_output_keeps_historical_default_when_unset(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WECHAT_STUDIO_DATA", None)
            flow = parser().parse_args(["flow"])
        self.assertEqual(flow.output, "reports/flow")

    def test_preview_dir_defaults_follow_data_dir(self):
        with patch.dict(os.environ, {"WECHAT_STUDIO_DATA": "/var/lib/wechat-studio"}):
            sync = parser().parse_args(["sync-articles"])
            upload = parser().parse_args(["upload-article", "--input", "article.md"])
        self.assertEqual(sync.preview_dir, "/var/lib/wechat-studio/output/previews")
        self.assertEqual(upload.preview_dir, "/var/lib/wechat-studio/output/previews")

    def test_preview_dir_keeps_historical_default_when_unset(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WECHAT_STUDIO_DATA", None)
            sync = parser().parse_args(["sync-articles"])
            upload = parser().parse_args(["upload-article", "--input", "article.md"])
        self.assertEqual(sync.preview_dir, "output/previews")
        self.assertEqual(upload.preview_dir, "output/previews")

    def test_explicit_preview_dir_is_not_rewritten(self):
        with patch.dict(os.environ, {"WECHAT_STUDIO_DATA": "/var/lib/wechat-studio"}):
            sync = parser().parse_args(["sync-articles", "--preview-dir", "custom/previews"])
            upload = parser().parse_args(
                ["upload-article", "--input", "article.md", "--preview-dir", "custom/previews"])
        self.assertEqual(sync.preview_dir, "custom/previews")
        self.assertEqual(upload.preview_dir, "custom/previews")

    def test_explicit_paths_are_not_rewritten(self):
        with patch.dict(os.environ, {"WECHAT_STUDIO_DATA": "/var/lib/wechat-studio"}):
            args = parser().parse_args([
                "--state", "state/wechat.sqlite3", "demo", "--output", "reports/demo"])
        self.assertEqual(args.state, "state/wechat.sqlite3")
        self.assertEqual(args.output, "reports/demo")

    def test_control_characters_are_rejected(self):
        with patch.dict(os.environ, {"WECHAT_STUDIO_DATA": "/tmp/studio\n"}):
            with self.assertRaisesRegex(WorkflowError, "invalid_data_dir"):
                parser().parse_args(["status"])

    def test_status_opens_the_data_directory_not_the_working_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cwd, data = root / "checkout", root / "data"
            cwd.mkdir()
            env = {
                "PATH": os.defpath,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONPATH": str(ROOT),
                "WECHAT_STUDIO_DATA": str(data),
            }
            result = subprocess.run(
                [sys.executable, "-m", "wechat_studio", "status"],
                cwd=cwd, env=env, text=True, capture_output=True, timeout=20, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            status = json.loads(result.stdout)
            self.assertEqual(status["mode"], "mock")
            self.assertFalse(status["schedule_enabled"])
            self.assertFalse(status["upload_enabled"])
            self.assertTrue((data / "state" / "wechat.sqlite3").is_file())
            self.assertFalse((cwd / "state").exists())

    def test_preview_only_writes_into_the_data_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cwd, data = root / "checkout", root / "data"
            cwd.mkdir()
            folder = root / "articles" / "demo-article"
            folder.mkdir(parents=True)
            (folder / "index.md").write_text(
                "---\n"
                "title: 数据目录预览\n"
                "author: 内容工作室\n"
                "abstract: 验证预览写入数据目录。\n"
                "theme: default\n"
                "---\n\n"
                "这是正文第一段，用来验证预览落点。\n",
                encoding="utf-8")
            env = {
                "PATH": os.defpath,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONPATH": str(ROOT),
                "WECHAT_STUDIO_DATA": str(data),
            }
            result = subprocess.run(
                [sys.executable, "-m", "wechat_studio", "sync-articles",
                 "--articles", str(root / "articles"), "--preview-only"],
                cwd=cwd, env=env, text=True, capture_output=True, timeout=20, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            item = json.loads(result.stdout)["articles"][0]
            self.assertEqual(item["status"], "preview")
            self.assertTrue((data / "output" / "previews" / "demo-article.html").is_file())
            self.assertTrue(Path(item["preview"]).is_file())
            self.assertFalse((cwd / "output").exists())


if __name__ == "__main__":
    unittest.main()
