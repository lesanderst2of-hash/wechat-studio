"""Prefix install lays out the loopback unit and the draft-only daily cron."""

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DeployInstallTests(unittest.TestCase):
    def test_prefix_install_keeps_draft_gates_and_tightens_credentials(self):
        with tempfile.TemporaryDirectory() as temp:
            prefix = Path(temp) / "root"
            env = os.environ.copy()
            env["WECHAT_STUDIO_INSTALL_PREFIX"] = str(prefix)
            env.pop("WECHAT_STUDIO_DATA", None)
            first = subprocess.run(
                ["bash", str(ROOT / "deploy" / "install.sh")],
                cwd=ROOT, env=env, text=True, capture_output=True, timeout=60, check=False,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            conf = prefix / "etc" / "wechat-studio"
            data = prefix / "var" / "lib" / "wechat-studio"
            opt = prefix / "opt" / "wechat-studio"
            unit = (prefix / "etc" / "systemd" / "system" / "wechat-studio-control.service").read_text(
                encoding="utf-8")
            cron = (prefix / "etc" / "cron.d" / "wechat-studio-select").read_text(encoding="utf-8")
            cfg = json.loads((conf / "wechat.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["mode"], "mock")
            self.assertFalse(cfg["schedule_enabled"])
            self.assertFalse(cfg["upload_enabled"])
            self.assertFalse(cfg["paid_model_enabled"])
            self.assertEqual(cfg["daily_candidate_limit"], 5)
            self.assertEqual(cfg["budget"]["daily_usd"], 1.5)
            self.assertFalse(cfg["draft_only_auto_approve"])
            self.assertFalse((conf / "credentials.json").exists())
            exec_lines = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
            self.assertEqual(exec_lines, [
                "ExecStart=/usr/bin/python3 -m wechat_studio.control --port 8787"])
            self.assertIn("Restart=always", unit)
            self.assertIn("127.0.0.1", unit)
            self.assertNotIn("0.0.0.0", "\n".join(exec_lines))
            command_lines = [line for line in cron.splitlines()
                             if line.strip() and not line.startswith("#") and not line.startswith("SHELL=")
                             and not line.startswith("PATH=") and not line.startswith("CRON_TZ=")
                             and not line.startswith("WECHAT_STUDIO_DATA=")]
            self.assertEqual(len(command_lines), 1)
            self.assertIn(" sync-articles ", command_lines[0])
            self.assertIn("pull-articles.sh", command_lines[0])
            self.assertIn("--live", command_lines[0])
            self.assertIn("--allow-live", command_lines[0])
            self.assertIn("*/10 * * * *", command_lines[0])
            for forbidden in ("--release", "--confirm-release", "freepublish", "mass/send",
                              "git push", "daily-drafts"):
                self.assertNotIn(forbidden, command_lines[0])
            pull = (opt / "deploy" / "pull-articles.sh").read_text(encoding="utf-8")
            self.assertNotRegex(pull, r"git\s+push")
            self.assertNotRegex(pull, r"git\s+commit")
            self.assertIn("pull --ff-only", pull)
            self.assertTrue((opt / "wechat_studio" / "control.py").is_file())
            self.assertFalse((opt / ".git").exists())
            marker = data / "state" / "keep.txt"
            marker.write_text("keep", encoding="utf-8")
            secret = conf / "credentials.json"
            token = "unit-" + os.urandom(8).hex()
            secret.write_text('{"app_id":"wx-unit","app_secret":"' + token + '"}\n', encoding="utf-8")
            secret.chmod(0o644)
            github = conf / "github.token"
            github_token = "ghu_" + os.urandom(8).hex()
            github.write_text(github_token + "\n", encoding="utf-8")
            github.chmod(0o644)
            deploy_key = conf / "github-deploy-key"
            deploy_secret = "key-" + os.urandom(8).hex()
            deploy_key.write_text(deploy_secret + "\n", encoding="utf-8")
            deploy_key.chmod(0o644)
            second = subprocess.run(
                ["bash", str(ROOT / "deploy" / "install.sh")],
                cwd=ROOT, env=env, text=True, capture_output=True, timeout=60, check=False,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(github.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(deploy_key.stat().st_mode), 0o600)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
            copied = list(opt.rglob("*"))
            self.assertFalse(any(path.name == "credentials.json" for path in copied))
            blob = "\n".join(path.read_text(encoding="utf-8", errors="ignore")
                             for path in copied if path.is_file() and path.stat().st_size < 2_000_000)
            self.assertNotIn(token, blob)
            self.assertNotIn(github_token, blob)
            self.assertNotIn(deploy_secret, blob)
            self.assertTrue((data / "installed-commit").is_file())
            self.assertTrue((data / "previous-commit").is_file())


if __name__ == "__main__":
    unittest.main()
