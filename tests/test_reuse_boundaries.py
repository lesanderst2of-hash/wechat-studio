"""Local provenance and capability boundaries; no upstream checkout is needed."""

import ast
from contextlib import redirect_stderr
import fnmatch
import hashlib
import io
from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]
# Fixed independently of the current resource contents and the upstream cache.
LICENSE_SHA256 = "997f280b0baa4b3f7bc2bd74eae9402d5bde7979ac8990b9939643d5303c24a2"
JOIN_LINES_SHA256 = "2f63a0861f5a290c6ab0e4bd7925e6100ef92ab6a5a4858f872f6f48d8461d67"
SOURCE_COMMIT = "cba04015d50bf25051db771f967cfd3b20650de6"


# A fresh interpreter catches import-time side effects even when the main test
# process has already imported the modules. All account/X locations are guarded;
# the only X sentinel belongs to this test's temporary directory.
GUARDED_CHILD = r'''
import importlib
import importlib.abc
import json
import os
from pathlib import Path
import socket
import sys

project, forbidden = map(Path, sys.argv[1:3])
home = Path.home().absolute()
sys.path.insert(0, str(project))
original_dns = socket.getaddrinfo
attempts = []

def refuse(message):
    attempts.append(message)
    raise AssertionError(message)

def check_path(value, *, directory_scan=False):
    if not isinstance(value, (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(value)).absolute()
    if path == forbidden or forbidden in path.parents:
        refuse("X state/config/credential path attempted")
    if any(part in {".wechat-mp.env", ".wxrank.env", ".codebuddy.env", ".dispatch.json"}
           for part in path.parts):
        refuse("account credential discovery attempted")
    if directory_scan and path == home:
        refuse("home credential scan attempted")
    if any(part.startswith("wechat-workbuddy-review-") for part in path.parts):
        refuse("upstream checkout dependency attempted")

class NoUpstreamOrX(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"xautoposter", "wechat_draft", "hot_sources",
                                     "wxrank_topics", "dispatch"}:
            refuse("upstream or X module import attempted")

def audit(event, args):
    if event == "open" and args:
        check_path(args[0])
    if event in {"os.listdir", "os.scandir"} and args:
        check_path(args[0], directory_scan=True)
    if event in {"sqlite3.connect", "socket.getaddrinfo", "socket.connect", "socket.bind",
                 "socket.sendto", "http.client.connect", "http.client.send", "urllib.Request",
                 "subprocess.Popen", "os.system", "os.exec"}:
        refuse("external or database operation: " + event)

# stat/lstat are not Python audit events, so guard credential existence probes as
# well as opening a file. This still allows ordinary imports from the project.
for name in ("stat", "lstat"):
    original = getattr(os, name)
    def guarded_stat(path, *args, _original=original, **kwargs):
        check_path(path)
        return _original(path, *args, **kwargs)
    setattr(os, name, guarded_stat)

sys.meta_path.insert(0, NoUpstreamOrX())
sys.addaudithook(audit)
modules = ("wechat_studio.markdown_import", "wechat_studio.topic_signals",
           "wechat_studio.planning", "wechat_studio.readback", "wechat_studio.cli")
for name in modules:
    importlib.import_module(name)
    assert socket.getaddrinfo is original_dns, name + " changed global DNS"
assert not any(name == "xautoposter" or name.startswith("xautoposter.") for name in sys.modules)

if len(sys.argv) > 3:
    import contextlib
    import io
    from unittest.mock import patch
    from wechat_studio.cli import main
    from wechat_studio.config import settings

    snapshot, config, state = map(Path, sys.argv[3:6])
    before_config, before_snapshot = config.read_bytes(), snapshot.read_bytes()
    before_categories = settings(config)["categories"]
    output = io.StringIO()
    with contextlib.redirect_stdout(output), \
         patch("wechat_studio.cli.Workflow", side_effect=AssertionError("Workflow constructed")), \
         patch("wechat_studio.cli.select_topic", side_effect=AssertionError("selection attempted")), \
         patch("wechat_studio.pipeline.generate_topic", side_effect=AssertionError("generation attempted")), \
         patch("wechat_studio.models.MockChatTransport.post", side_effect=AssertionError("model dispatch")), \
         patch("wechat_studio.http_reader.PublicHTTPSReader.read", side_effect=AssertionError("source dispatch")):
        code = main(["--config", str(config), "--state", str(state), "hot-signals", "--input", str(snapshot)])
    report = json.loads(output.getvalue())
    assert code == 0, report
    assert config.read_bytes() == before_config
    assert snapshot.read_bytes() == before_snapshot
    assert settings(config)["categories"] == before_categories
    assert not state.parent.exists(), "state path created"
    assert report["network_calls"] == report["paid_calls"] == report["database_mutations"] == 0
    assert report["selection_ratios_changed"] is False
    assert report["verified"] is False
    assert report["evidence_status"] == "needs_primary_source"
    assert all(s["verified"] is False for s in report["signals"])
    print(json.dumps({"code": code, "report": report, "guarded_attempts": attempts}))
else:
    print(json.dumps({"imported": list(modules), "dns_unchanged": socket.getaddrinfo is original_dns,
                      "guarded_attempts": attempts}))
assert attempts == [], attempts
'''


class ReuseBoundaryTests(unittest.TestCase):
    def test_complete_mit_license_and_notice_are_packaged_resources(self):
        resources = files("wechat_studio").joinpath("resources", "licenses")
        license_bytes = resources.joinpath("WorkBuddy-MIT.txt").read_bytes()
        self.assertEqual(hashlib.sha256(license_bytes).hexdigest(), LICENSE_SHA256)
        notice = resources.joinpath("THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 静水流深", license_bytes.decode("utf-8"))
        self.assertIn("Copyright (c) 2026 静水流深", notice)
        self.assertIn(SOURCE_COMMIT, notice)
        self.assertIn("WorkBuddy-MIT.txt", notice)
        self.assertIn("join_lines", notice)

    def test_copy_of_join_lines_matches_documented_fragment_without_upstream_checkout(self):
        source = files("wechat_studio").joinpath("markdown_import.py").read_text(encoding="utf-8")
        node = next(n for n in ast.parse(source).body
                    if isinstance(n, ast.FunctionDef) and n.name == "join_lines")
        fragment = "".join(source.splitlines(keepends=True)[node.lineno - 1:node.end_lineno]).encode("utf-8")
        self.assertEqual(hashlib.sha256(fragment).hexdigest(), JOIN_LINES_SHA256)
        self.assertIn("Copyright (c) 2026 静水流深", source[:1500])
        self.assertIn(SOURCE_COMMIT, source[:1500])
        self.assertIn("resources/licenses/WorkBuddy-MIT.txt", source[:1500])

    def test_package_data_includes_license_and_notice_without_new_runtime_dependency(self):
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        patterns = metadata["tool"]["setuptools"]["package-data"]["wechat_studio"]
        for target in ("resources/licenses/WorkBuddy-MIT.txt", "resources/licenses/THIRD_PARTY_NOTICES.md"):
            with self.subTest(target=target):
                self.assertTrue(any(fnmatch.fnmatchcase(target, pattern) for pattern in patterns))
        self.assertEqual(metadata["project"]["dependencies"], [])

    def guarded_child(self, *args):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            fake_x = temp / "forbidden-x"
            fake_x.mkdir()
            sentinel = fake_x / "x.sqlite3"
            sentinel.write_bytes(b"temporary X sentinel must stay untouched")
            env = {"PATH": os.defpath, "PYTHONIOENCODING": "utf-8",
                   "X_STATE_PATH": str(sentinel), "X_CONFIG": str(fake_x / "settings.json"),
                   "DATABASE_URL": "sqlite:///" + str(sentinel),
                   "BUFFER_ACCESS_TOKEN": "fake-test-only-must-not-be-read",
                   "OPENAI_API_KEY": "fake-test-only-must-not-be-read",
                   "WECHAT_MP_SECRET": "fake-test-only-must-not-be-read",
                   "WXRANK_KEY": "fake-test-only-must-not-be-read"}
            result = subprocess.run([sys.executable, "-I", "-B", "-c", GUARDED_CHILD,
                                     str(ROOT), str(fake_x), *map(str, args)],
                                    cwd=temp, env=env, text=True, capture_output=True,
                                    timeout=20, check=False)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(sentinel.read_bytes(), b"temporary X sentinel must stay untouched")
            self.assertEqual(set(fake_x.iterdir()), {sentinel})
            return json.loads(result.stdout)

    def test_fresh_imports_do_not_change_dns_scan_credentials_or_contact_external_services(self):
        result = self.guarded_child()
        self.assertEqual(result["guarded_attempts"], [])
        self.assertTrue(result["dns_unchanged"])
        self.assertEqual(len(result["imported"]), 5)

    def test_hot_signals_cli_is_offline_and_does_not_construct_workflow_or_modify_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            snapshot, config = temp / "snapshot.json", temp / "config.json"
            snapshot.write_text(json.dumps({"date": "2026-10-19", "hot_now": [{
                "title": "合成测试选题线索", "url": "https://example.com/synthetic", "source": "Fixture",
                "published": "10-19 08:00", "group": "AI", "platforms": 5, "sources": ["Fixture"],
                "merge": "candidate", "members": []}], "groups": {}}, ensure_ascii=False), encoding="utf-8")
            config.write_text(json.dumps({"source_network_enabled": True,
                "source_allowed_domains": ["example.com"], "upload_enabled": True,
                "categories": {"ai_tools": 0.6, "product_updates": 0.3, "project_intro": 0.1}}), encoding="utf-8")
            state = temp / "must-not-be-created" / "wechat.sqlite3"
            result = self.guarded_child(snapshot, config, state)
            self.assertEqual(result["code"], 0)
            self.assertEqual(result["guarded_attempts"], [])
            lead = result["report"]["signals"][0]
            self.assertEqual(lead["reported_cluster_size"], 5)
            self.assertIsNone(lead["independent_evidence_count"])
            self.assertIsNone(lead["independent_platform_count"])
            self.assertFalse(state.parent.exists())

    def test_publish_mass_send_and_reviewed_bypass_have_no_cli_entry(self):
        from wechat_studio.cli import parser

        unavailable = (["publish"], ["mass"], ["mass-send"], ["mass_send"], ["send"],
                       ["upload", "draft-id", "--confirm-upload", "--reviewed"],
                       ["approve", "draft-id", "--reviewer", "fixture-reviewer", "--reviewed"],
                       ["compose", "--input", "fixture.json", "--reviewed"],
                       ["prepare-markdown", "--input", "fixture.json", "--markdown", "body.md", "--reviewed"])
        for argv in unavailable:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                parser().parse_args(argv)
            self.assertEqual(error.exception.code, 2)

    def test_no_publication_or_mass_send_adapter_or_workflow_methods(self):
        from wechat_studio.adapter import MockWechatAdapter
        from wechat_studio.wechat_api import WechatAPIAdapter
        from wechat_studio.workflow import Workflow

        for target in (MockWechatAdapter, WechatAPIAdapter, Workflow):
            for name in ("publish", "mass", "mass_send", "send", "broadcast", "freepublish"):
                with self.subTest(target=target.__name__, method=name):
                    self.assertFalse(hasattr(target, name))


if __name__ == "__main__":
    unittest.main()
