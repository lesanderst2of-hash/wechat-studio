"""Cross-module acceptance with prerecorded sources/models and a local HTTP service."""

import copy
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.cli import main, pipeline_demo
from wechat_studio.collection import collect_sources, enrich_topic, fixture_transport, load_fixture_sources
from wechat_studio.composition import FixtureCompositionClient
from wechat_studio.demo import demo_resources
from wechat_studio.editorial import CHECKLIST
from wechat_studio.pipeline import generate_topic
from wechat_studio.safety import WorkflowError
from wechat_studio.sources import select_topic
from wechat_studio.wechat_api import MockWechatHTTP, WechatAPIAdapter
from wechat_studio.workflow import Workflow


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = Workflow(self.root / "state.sqlite3", clock=lambda: NOW)
        self.addCleanup(self.work.close)
        with demo_resources(self.root / "input") as source:
            self.article = json.loads(source.read_text())
            self.base = source.parent
        self.client = FixtureCompositionClient()
        self.topic = copy.deepcopy(self.client.fixture["topic"])

    def generate(self, **changes):
        return generate_topic(self.work, changes.get("topic", self.topic),
            changes.get("evidence", self.article["sources"]),
            changes.get("assets", self.article["assets"]), self.base, self.root / "preview",
            client=changes.get("client", self.client), retry=changes.get("retry", False))

    def test_collection_and_retrieval_never_automatically_verify_evidence(self):
        specs, transport = load_fixture_sources(), fixture_transport()
        report = collect_sources(self.work.store, specs, transport, self.work.cfg, now=NOW)
        self.assertEqual(report["imported"], 1)
        topic = select_topic(self.work.store, self.work.cfg)
        spec = next(s for s in specs if s["id"] == topic["source_id"])
        evidence = enrich_topic(topic, spec, transport, now=NOW)
        self.assertFalse(evidence["verified"])
        self.assertIsNone(evidence["published_at"])
        with self.assertRaisesRegex(WorkflowError, "composition_evidence_insufficient"):
            self.generate(evidence=[{**self.article["sources"][0], "verified": False}])
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.work.store.costs()["calls"], [])

    def test_two_role_calls_rules_preview_and_explicit_human_boundary(self):
        with patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")), \
                patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")):
            result = self.generate()
        self.assertEqual(result["state"], "awaiting_approval", result)
        self.assertEqual(result["generation_state"], "prepared")
        self.assertTrue(result["independent_review"]["passed"])
        self.assertEqual([c["role"] for c in self.client.calls], ["writer", "independent_reviewer"])
        self.assertTrue(Path(result["preview"]["preview_html"]).is_file())
        self.assertIsNone(self.work.store.get(result["id"])["approval"])
        self.assertEqual(self.work.store.costs()["actual_paid_usd"], 0)
        self.assertEqual(result["actual_wechat_uploads"], 0)
        with self.assertRaisesRegex(WorkflowError, "upload_disabled"):
            self.work.upload(result["id"], confirmed=True)

    def test_repeated_and_renumbered_tasks_reuse_job_without_calls_or_budget(self):
        first = self.generate()
        before = self.work.store.costs()
        second = self.generate()
        renamed = {**self.topic, "topic_id": "different-topic", "article_id": "different-article"}
        third = self.generate(topic=renamed)
        self.assertEqual(first, second)
        self.assertEqual(third["id"], first["id"])
        self.assertEqual(third["candidate_id"], first["id"])
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(self.work.store.costs(), before)
        self.assertEqual(self.work.store.db.execute("SELECT count(*) FROM wc_generation_jobs").fetchone()[0], 1)

    def test_different_packet_same_article_reports_existing_candidate(self):
        self.work.cfg["daily_candidate_limit"] = 2
        first = self.generate()
        # The authoring inputs differ while generated content happens to be equal.
        assets = copy.deepcopy(self.article["assets"])
        (self.base / "alternate").mkdir()
        for asset in assets:
            old = self.base / asset["path"]
            new = self.base / "alternate" / old.name
            new.write_bytes(old.read_bytes())
            asset["path"] = str(new.relative_to(self.base))
        result = self.generate(topic={**self.topic, "topic_id": "second", "article_id": "second"}, assets=assets)
        self.assertEqual(result["generation_state"], "duplicate", result)
        self.assertEqual(result["duplicate_of"], first["id"])
        self.assertEqual(result["state"], "awaiting_approval")
        self.assertEqual(result["preview"], first["preview"])
        self.assertEqual(len(self.work.store.all()), 1)

    def test_failed_generation_occupies_daily_slot_before_another_call(self):
        self.work.cfg["daily_candidate_limit"] = 1
        client = FixtureCompositionClient("timeout")
        first = self.generate(client=client)
        self.assertEqual(first["reason"], "composition_timeout")
        different = {**self.topic, "topic_id": "other", "article_id": "other", "author": "另一作者"}
        with self.assertRaisesRegex(WorkflowError, "daily_candidate_limit"):
            self.generate(topic=different)
        self.assertEqual(self.client.calls, [])
        manual = fixture(self.root)
        with self.assertRaisesRegex(WorkflowError, "daily_candidate_limit"):
            self.work.prepare(manual, self.root, self.root / "manual-preview")

    def test_manual_candidate_reserves_daily_slot_before_model_call(self):
        self.work.cfg["daily_candidate_limit"] = 1
        manual = fixture(self.root)
        self.work.cfg.update(config())
        self.work.prepare(manual, self.root, self.root / "manual-preview")
        with self.assertRaisesRegex(WorkflowError, "daily_candidate_limit"):
            self.generate()
        self.assertEqual(self.client.calls, [])

    def test_article_and_daily_budget_exhaustion_stop_before_writer(self):
        for key, code in (("per_article_usd", "article_budget_exhausted"),
                          ("daily_usd", "daily_budget_exhausted")):
            with self.subTest(key=key):
                work = Workflow(self.root / (key + ".sqlite3"), {"budget": {key: .019}}, clock=lambda: NOW)
                try:
                    result = generate_topic(work, self.topic, self.article["sources"], self.article["assets"],
                        self.base, self.root / key, client=self.client)
                    self.assertEqual(result["reason"], code)
                    self.assertEqual(work.store.costs()["calls"], [])
                finally:
                    work.close()
        self.assertEqual(self.client.calls, [])

    def test_budget_recovery_continues_without_repeating_writer_or_reviewer(self):
        self.work.cfg["budget"]["per_article_usd"] = .035
        result = self.generate()
        self.assertEqual(result["reason"], "article_budget_exhausted")
        self.assertEqual(result["state"], "skipped")
        self.work.cfg["budget"]["per_article_usd"] = .1
        self.assertEqual(self.generate()["state"], "skipped")
        result = self.generate(retry=True)
        self.assertEqual(result["state"], "awaiting_approval", result)
        self.assertEqual(len(self.client.calls), 2)

    def test_reviewer_budget_exhaustion_and_resume_has_single_writer(self):
        self.work.cfg["budget"]["per_article_usd"] = .025
        self.assertEqual(self.generate()["reason"], "article_budget_exhausted")
        self.assertEqual(len(self.client.calls), 1)
        self.work.cfg["budget"]["per_article_usd"] = .1
        result = self.generate(retry=True)
        self.assertEqual(result["state"], "awaiting_approval")
        self.assertEqual([c["role"] for c in self.client.calls], ["writer", "independent_reviewer"])

    def test_refusal_and_bounded_explicit_retries_preserve_unsettled_costs(self):
        self.client = FixtureCompositionClient("refusal")
        self.work.cfg["budget"]["per_article_usd"] = .3
        for index in range(3):
            result = self.generate(retry=index > 0)
            self.assertEqual(result["reason"], "composition_refused")
        result = self.generate(retry=True)
        self.assertEqual(result["reason"], "retry_limit")
        self.assertEqual(len(self.client.calls), 3)
        costs = self.work.store.costs()
        self.assertTrue(all(c["state"] == "reserved" for c in costs["calls"]))
        self.assertAlmostEqual(costs["simulated_reserved_usd"], .06)
        self.assertEqual(costs["actual_paid_usd"], 0)

    def test_independent_rejection_cannot_be_overridden_by_retry(self):
        result = self.generate(client=FixtureCompositionClient("reviewer_reject"))
        self.assertEqual(result["generation_state"], "review_rejected")
        self.assertEqual(self.work.store.all(), [])
        with self.assertRaisesRegex(WorkflowError, "independent_review_rejected"):
            self.generate(retry=True)
        self.assertEqual(self.client.calls, [])

    def test_review_timeout_resumes_saved_writer_without_auto_retry(self):
        self.client = FixtureCompositionClient("reviewer_timeout")
        result = self.generate()
        self.assertEqual(result["reason"], "composition_timeout")
        self.assertEqual(self.generate()["reason"], "composition_timeout")
        resumed = FixtureCompositionClient()
        result = self.generate(client=resumed, retry=True)
        self.assertEqual(result["state"], "awaiting_approval")
        self.assertEqual([c["role"] for c in resumed.calls], ["independent_reviewer"])
        self.assertTrue(any(c["state"] == "reserved" for c in self.work.store.costs()["calls"]))

    def test_x_asset_authorization_stops_before_simulation(self):
        assets = copy.deepcopy(self.article["assets"])
        assets[0]["scope"] = "x"
        with self.assertRaisesRegex(WorkflowError, "wechat_image_authorization_required"):
            self.generate(assets=assets)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.work.store.costs()["calls"], [])

    def test_pipeline_demo_is_repeatable_and_cannot_upload(self):
        with patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")):
            first = pipeline_demo(self.work, self.root / "demo-preview")
            again = pipeline_demo(self.work, self.root / "demo-preview")
        self.assertEqual(first["state"], "awaiting_approval", first)
        self.assertEqual(again["id"], first["id"])
        self.assertFalse(first["retrieved_document"]["verified"])
        self.assertEqual(self.work.store.db.execute("SELECT count(*) FROM wc_operations").fetchone()[0], 0)

    def test_repeated_demo_revalidates_current_schema_instead_of_returning_latest_job(self):
        from wechat_studio.composition import WRITE_SCHEMA
        first = pipeline_demo(self.work, self.root / "demo-preview")
        changed = {**WRITE_SCHEMA, "description": "changed application policy"}
        with patch("wechat_studio.composition.WRITE_SCHEMA", changed):
            with self.assertRaisesRegex(WorkflowError, "generation_input_conflict"):
                pipeline_demo(self.work, self.root / "other-preview")
        self.assertEqual(self.work.store.get(first["id"])["state"], "awaiting_approval")
        self.assertFalse((self.root / "other-preview").exists())


class APIWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.article = fixture(self.root)
        self.work = Workflow(self.root / "state.sqlite3", config(draft_backend="wechat_api_mock"), clock=lambda: NOW)
        self.addCleanup(self.work.close)
        self.row = self.work.prepare(self.article, self.root, self.root / "preview")
        self.work.approve(self.row["id"], "模拟测试审核员", {k: True for k in CHECKLIST})
        self.work.cfg["upload_enabled"] = True  # Test-only opt-in; no live transport exists.

    def test_api_backend_default_workflow_and_receipt_reconciliation(self):
        with patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")):
            result = self.work.upload(self.row["id"], confirmed=True)
            check = self.work.reconcile(self.row["id"])
        self.assertEqual(result["state"], "draft_uploaded", result)
        self.assertTrue(result["receipt"]["simulation"])
        self.assertEqual(result["receipt"]["receipt_protocol"], "wechat_api_mock_v1")
        self.assertTrue(check["confirmed"], check)
        self.assertEqual(check["delivery_writes"], 0)
        self.assertEqual(self.work._adapter().list_drafts()["total_count"], 1)
        self.assertEqual(self.work.upload(self.row["id"], confirmed=True)["receipt"], result["receipt"])

    def test_backend_switch_and_lost_history_fail_closed(self):
        self.work.upload(self.row["id"], confirmed=True)
        self.work.cfg["draft_backend"] = "mock"
        with self.assertRaisesRegex(WorkflowError, "draft_backend_change_requires_new_state"):
            self.work._adapter()
        self.work.cfg["draft_backend"] = "wechat_api_mock"
        Path(str(self.work.store.path) + ".wechat-api-server.sqlite3").unlink()
        with self.assertRaisesRegex(WorkflowError, "mock_remote_history_missing"):
            self.work._adapter()

    def test_unknown_create_reconciles_by_payload_and_never_duplicates(self):
        server = MockWechatHTTP(self.root / "remote.sqlite3", "unknown_after_commit")
        self.work.adapter = WechatAPIAdapter(self.root / "journal.sqlite3", transport=server)
        self.work._default_adapter = False
        result = self.work.upload(self.row["id"], confirmed=True)
        self.assertEqual(result["state"], "draft_uploaded", result)
        self.assertEqual(self.work.adapter.list_drafts()["total_count"], 1)
        self.assertTrue(self.work.reconcile(self.row["id"])["confirmed"])

    def test_unknown_before_commit_stays_unknown_on_repeated_upload(self):
        server = MockWechatHTTP(self.root / "remote.sqlite3", "unknown_before_commit")
        self.work.adapter = WechatAPIAdapter(self.root / "journal.sqlite3", transport=server)
        self.work._default_adapter = False
        for _ in range(2):
            result = self.work.upload(self.row["id"], confirmed=True)
            self.assertEqual(result["state"], "upload_unknown", result)
        self.assertEqual(sum(c["path"] == "/cgi-bin/draft/add" for c in server.calls), 1)
        self.assertEqual(self.work.adapter.list_drafts()["total_count"], 0)

    def test_cli_pipeline_defaults_do_not_enable_api_upload(self):
        import contextlib
        import io
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--state", str(self.root / "cli.sqlite3"), "pipeline-demo", "--output", str(self.root / "cli")],
                        clock=lambda: NOW)
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "awaiting_approval")
        self.assertEqual(result["actual_wechat_uploads"], 0)


if __name__ == "__main__":
    unittest.main()
