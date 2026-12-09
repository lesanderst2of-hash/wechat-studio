"""Portable demo resources and trustworthy feedback sample identities; offline only."""

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import timedelta
from importlib.resources import files
from pathlib import Path

from wechat_studio.demo import demo_resources
from wechat_studio.feedback import import_feedback, recommendations
from wechat_studio.safety import WorkflowError, canonical
from wechat_studio.workflow import Workflow
from tests.helpers import NOW, config, fixture

ROOT = Path(__file__).resolve().parents[1]


class DemoResourceTests(unittest.TestCase):
    def test_resources_match_source_example_and_persist_without_rewriting_dates(self):
        bundled = files("wechat_studio").joinpath("resources", "demo")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "state-demo-resources"
            with demo_resources(directory) as source:
                data = json.loads(source.read_text())
                self.assertEqual(source.read_bytes(), (ROOT / "examples/wechat/article.json").read_bytes())
                for asset in data["assets"]:
                    self.assertEqual((source.parent / asset["path"]).read_bytes(),
                                     bundled.joinpath(*asset["path"].split("/")).read_bytes())
            self.assertTrue(source.is_file(), "Queue asset paths must survive context exit")
            with demo_resources(directory) as again:
                self.assertEqual(again.read_bytes(), source.read_bytes())
                self.assertEqual(json.loads(again.read_text())["sources"], data["sources"])

    def test_edited_cache_is_rejected_instead_of_silently_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "demo"
            with demo_resources(directory) as source:
                source.write_text("edited by operator")
            with self.assertRaisesRegex(WorkflowError, "demo_resource_conflict_use_new_state"):
                with demo_resources(directory):
                    pass
            self.assertEqual(source.read_text(), "edited by operator")

    def test_symlink_cache_and_parent_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            actual = root / "actual"
            actual.mkdir()
            linked = root / "linked"
            linked.symlink_to(actual, target_is_directory=True)
            for destination in (linked, linked / "child"):
                with self.subTest(destination=destination), self.assertRaises(WorkflowError):
                    with demo_resources(destination):
                        pass
            self.assertEqual(list(actual.iterdir()), [])

    def test_old_evidence_is_rejected_without_advancing_retrieval_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with demo_resources(root / "demo") as source:
                article = json.loads(source.read_text())
                before = [s["retrieved_at"] for s in article["sources"]]
                work = Workflow(root / "state.sqlite3", clock=lambda: NOW + timedelta(days=30))
                try:
                    row = work.prepare(article, source.parent, root / "preview")
                    self.assertEqual(row["state"], "review_failed")
                    self.assertIn("source_evidence_invalid", row["review"]["blockers"])
                    self.assertEqual([s["retrieved_at"] for s in row["article"]["sources"]], before)
                finally:
                    work.close()

    def test_wheel_has_demo_resources_and_cli_works_from_unrelated_directory(self):
        build_python = os.environ.get("WECHAT_TEST_BUILD_PYTHON")
        if not build_python and importlib.util.find_spec("setuptools"):
            build_python = sys.executable
        if not build_python:
            self.skipTest("No local setuptools backend; set WECHAT_TEST_BUILD_PYTHON without installing")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            shutil.copy(ROOT / "pyproject.toml", source / "pyproject.toml")
            shutil.copytree(ROOT / "wechat_studio", source / "wechat_studio",
                            ignore=shutil.ignore_patterns("__pycache__"))
            wheel_dir = root / "wheel"
            wheel_dir.mkdir()
            built = subprocess.run([build_python, "-c", "import setuptools.build_meta; "
                "setuptools.build_meta.build_wheel(" + repr(str(wheel_dir)) + ")"],
                cwd=source, capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(built.returncode, 0, built.stderr)
            wheels = list(wheel_dir.glob("wechat_content_studio-*.whl"))
            self.assertEqual(len(wheels), 1, "Backend must support pyproject project metadata")
            with zipfile.ZipFile(wheels[0]) as archive:
                self.assertIn("wechat_studio/resources/demo/article.json", archive.namelist())
                self.assertIn("wechat_studio/resources/demo/assets/cover.png", archive.namelist())
                self.assertIn("wechat_studio/resources/composition/ollama.json", archive.namelist())
                self.assertIn("wechat_studio/resources/collection/sources.json", archive.namelist())
                self.assertIn("wechat_studio/resources/collection/original/structured-outputs.txt",
                              archive.namelist())
                installed = root / "installed"
                archive.extractall(installed)
            # Freeze the workflow clock only for this local fixture demonstration. Sources
            # remain unmodified, and the real CLI retains current-time freshness checks.
            script = ("import sys;sys.path.insert(0," + repr(str(installed)) + ");"
                "from datetime import datetime;import wechat_studio.workflow as w;"
                "at=datetime.fromisoformat(sys.argv[1]);"
                "original=w.Workflow.__init__;"
                "w.Workflow.__init__=lambda self,*a,**k:original(self,*a,"
                "clock=lambda:at,**k);"
                "from wechat_studio.cli import main;raise SystemExit(main([\"--state\","
                "sys.argv[2],sys.argv[4] if len(sys.argv)>4 else \"demo\",\"--output\",sys.argv[3]]+sys.argv[5:]))")
            run = subprocess.run([sys.executable, "-c", script, "2026-10-19T04:00:00+00:00",
                                  str(root / "state.sqlite3"), str(root / "previews")],
                                 cwd=root, capture_output=True,
                                 text=True, timeout=30, check=False)
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
            row = json.loads(run.stdout)
            self.assertEqual(row["state"], "awaiting_approval")
            self.assertTrue(Path(row["preview"]["preview_html"]).is_file())
            pipeline = subprocess.run([sys.executable, "-c", script, "2026-10-19T04:00:00+00:00",
                                      str(root / "pipeline.sqlite3"), str(root / "pipeline-preview"),
                                      "pipeline-demo"], cwd=root, capture_output=True, text=True,
                                     timeout=30, check=False)
            self.assertEqual(pipeline.returncode, 0, pipeline.stderr + pipeline.stdout)
            generated = json.loads(pipeline.stdout)
            self.assertEqual(generated["state"], "awaiting_approval")
            self.assertEqual(generated["actual_paid_usd"], 0)
            self.assertEqual(generated["actual_wechat_uploads"], 0)
            general = subprocess.run([sys.executable, "-c", script, "2026-10-19T04:00:00+00:00",
                                      str(root / "general.sqlite3"), str(root / "general-preview"), "compose",
                                      "--input", str(ROOT / "examples/wechat/composition-input.json"),
                                      "--responses", str(ROOT / "examples/wechat/model.responses.json")],
                                     cwd=root, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(general.returncode, 0, general.stderr + general.stdout)
            generic = json.loads(general.stdout)
            self.assertEqual(generic["state"], "awaiting_approval")
            self.assertEqual(generic["writer_receipt"]["protocol_version"], "chat-completions-text-v1")
            self.assertEqual(generic["actual_paid_usd"], 0)
            planned = subprocess.run([sys.executable, "-c", script, "2026-10-19T04:00:00+00:00",
                                      str(root / "never-created.sqlite3"), str(root / "model-plan.json"), "model-plan",
                                      "--input", str(ROOT / "examples/wechat/composition-input.json")],
                                     cwd=root, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(planned.returncode, 0, planned.stderr + planned.stdout)
            self.assertFalse(json.loads(planned.stdout)["ready_for_paid_calls"])
            self.assertFalse((root / "never-created.sqlite3").exists())
            expired = subprocess.run([sys.executable, "-c", script, "2026-11-19T04:00:00+00:00",
                                      str(root / "expired.sqlite3"), str(root / "expired-preview")],
                                     cwd=root, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(expired.returncode, 3, expired.stderr + expired.stdout)
            stale = json.loads(expired.stdout)
            self.assertEqual(stale["state"], "review_failed")
            self.assertIn("source_evidence_invalid", stale["review"]["blockers"])


class FeedbackIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.work = Workflow(self.root / "state.sqlite3", config(), clock=lambda: NOW)
        self.article = fixture(self.root)
        self.work.prepare(self.article, self.root, self.root / "preview")
        self.row = {"id": "observed-1", "article_id": self.article["id"], "scope": "article",
                    "observed_at": "2026-10-19T02:00:00+00:00",
                    "period_start": "2026-10-18T00:00:00+00:00",
                    "period_end": "2026-10-19T00:00:00+00:00",
                    "measurement_method": "unit_test_fake_export_not_real_evidence",
                    "platform_article_id": "platform-1", "definitions": {"reads": "阅读次数"},
                    "reads": 10, "simulation": False}

    def tearDown(self):
        self.work.close()
        self.temp.cleanup()

    def put(self, row):
        return import_feedback(self.work.store, row, now=NOW)

    def advice(self):
        return recommendations(self.work.store, self.work.cfg, now=NOW)

    def test_same_local_article_cannot_inflate_samples_by_changing_platform_id(self):
        self.put(self.row)
        for i in range(1, 20):
            with self.assertRaisesRegex(WorkflowError, "article_platform_identity_conflict"):
                self.put({**self.row, "id": "observation-" + str(i),
                          "platform_article_id": "changed-" + str(i)})
        self.assertEqual(self.advice()["article_samples"], 1)
        self.assertEqual(self.advice()["status"], "collecting")

    def test_same_platform_article_cannot_be_bound_to_two_local_articles(self):
        self.put(self.row)
        other = copy.deepcopy(self.article)
        other["id"] = "second-article"
        self.work.store.create(other, "unique-second-article", self.work.day(), 2)
        with self.assertRaisesRegex(WorkflowError, "platform_article_identity_conflict"):
            self.put({**self.row, "id": "second-observation", "article_id": other["id"]})

    def test_latest_observation_uses_instant_instead_of_timezone_string_sort(self):
        self.put({**self.row, "observed_at": "2026-10-19T10:00:00+08:00", "reads": 100})
        self.put({**self.row, "id": "newer-utc", "observed_at": "2026-10-19T03:00:00+00:00",
                  "reads": 200})
        self.assertEqual(self.advice()["observations"][0]["reads"], 200)
        self.assertEqual(self.advice()["article_samples"], 1)

    def test_future_observation_and_future_period_are_rejected(self):
        with self.assertRaisesRegex(WorkflowError, "future_metric_observation"):
            self.put({**self.row, "observed_at": (NOW + timedelta(seconds=1)).isoformat()})
        with self.assertRaisesRegex(WorkflowError, "invalid_metric_period"):
            self.put({**self.row, "period_end": (NOW + timedelta(days=1)).isoformat()})

    def test_metric_metadata_must_be_nonempty_text(self):
        for value in (True, {}, {"method": "export"}, " "):
            with self.subTest(field="measurement_method", value=value):
                with self.assertRaisesRegex(WorkflowError, "metric_definition_required"):
                    self.put({**self.row, "measurement_method": value})
            with self.subTest(field="definitions", value=value):
                with self.assertRaisesRegex(WorkflowError, "metric_definition_required"):
                    self.put({**self.row, "definitions": {"reads": value}})
            with self.subTest(field="attribution_basis", value=value):
                with self.assertRaisesRegex(WorkflowError, "attribution_unconfirmed"):
                    self.put({**self.row, "article_follows_attributed": 1,
                              "definitions": {"reads": "阅读次数", "article_follows_attributed": "平台归因关注"},
                              "attribution_basis": value})

    def test_malformed_legacy_identities_and_metadata_are_excluded_without_crashing(self):
        self.put(self.row)
        invalid = [
            {**self.row, "platform_article_id": {"not": "an identifier"}},
            {**self.row, "platform_article_id": ["not", "an identifier"]},
            {**self.row, "platform_article_id": True},
            {**self.row, "measurement_method": True},
            {**self.row, "definitions": {"reads": {"not": "a definition"}}},
            {**self.row, "attribution_basis": True},
        ]
        for i, row in enumerate(invalid):
            row["id"] = "bad-legacy-" + str(i)
            self.work.store.db.execute("INSERT INTO wc_feedback VALUES(?,?,?,?)",
                (row["id"], row["article_id"], canonical(row), row["observed_at"]))
        self.put({**self.row, "id": "valid-after-legacy"})
        result = self.advice()
        self.assertEqual(result["invalid_legacy_observations"], len(invalid))
        self.assertEqual(result["article_samples"], 1)
        self.assertEqual(result["status"], "collecting")

    def test_legacy_conflicts_and_future_observations_are_excluded_from_sample_count(self):
        future = {**self.row, "id": "future", "platform_article_id": "future-platform",
                  "observed_at": "2099-01-01T00:00:00+00:00"}
        for row in (self.row, {**self.row, "id": "conflicting", "platform_article_id": "changed"}, future):
            self.work.store.db.execute("INSERT INTO wc_feedback VALUES(?,?,?,?)",
                (row["id"], row["article_id"], canonical(row), row["observed_at"]))
        result = self.advice()
        self.assertEqual(result["article_samples"], 0)
        self.assertEqual(result["excluded_identity_conflicts"], 1)
        self.assertEqual(result["excluded_future_observations"], 1)
        self.assertEqual(result["status"], "collecting")


if __name__ == "__main__":
    unittest.main()
