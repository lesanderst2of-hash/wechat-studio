"""Our evidence planning and pending-content gates; no upstream tests executed."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.cli import main
from wechat_studio.composition import FixtureCompositionClient, build_write_request, propose_article
from wechat_studio.config import settings
from wechat_studio.editorial import CHECKLIST
from wechat_studio.planning import build_editorial_plan, pending_content
from wechat_studio.pipeline import generate_topic
from wechat_studio.safety import WorkflowError, canonical
from wechat_studio.workflow import Workflow


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.client = FixtureCompositionClient()
        self.packet = json.loads(Path("examples/wechat/composition-input.json").read_text())
        self.topic, self.evidence = self.packet["topic"], self.packet["evidence"]

    def plan(self, **kwargs):
        return build_editorial_plan(self.topic, self.evidence, cfg=settings(), now=NOW, **kwargs)

    def test_plan_binds_readers_angle_evidence_and_remains_repeatable(self):
        first = self.plan()
        self.assertTrue(first["ready_for_draft"])
        self.assertEqual(first, self.plan(supplied=first))
        self.assertEqual(first["stages"], ["material", "target_reader", "angle", "outline", "draft", "editor_check"])
        self.assertEqual(first["pending_items"], [])
        self.assertTrue(first["target_reader"])
        self.assertEqual(first["source_ids"], [s["id"] for s in self.evidence])
        self.assertNotIn("15%", canonical(first))
        request = build_write_request(self.topic, self.evidence, self.packet["assets"], cfg=settings(), now=NOW)
        self.assertEqual(json.loads(request["messages"][1]["content"])["editorial_plan"], first)

    def test_missing_facts_leave_explicit_pending_instead_of_invented_outline_support(self):
        plan = build_editorial_plan(self.topic, [], cfg=settings(), now=NOW)
        self.assertFalse(plan["ready_for_draft"])
        self.assertEqual(plan["source_ids"], [])
        self.assertIn("primary-evidence", [p["id"] for p in plan["pending_items"]])
        self.assertTrue(all(not s["source_ids"] for s in plan["outline"]))

    def test_experience_and_quote_pending_stop_before_any_model_call(self):
        supplied = {"target_reader": "考虑接入工具的产品负责人", "angle": "依据官方资料介绍边界",
                    "pending_items": [{"id": "real-test", "kind": "experience", "description": "补充实际测试记录，或删去亲测段落。"}]}
        self.topic["editorial_plan"] = supplied
        with self.assertRaisesRegex(WorkflowError, "editorial_material_pending"):
            propose_article(self.topic, self.evidence, self.packet["assets"], self.client, cfg=settings(), now=NOW)
        self.assertEqual(self.client.calls, [])
        self.assertFalse(self.plan()["ready_for_draft"])

    def test_outline_cannot_promote_an_unverified_signal_to_evidence(self):
        with self.assertRaisesRegex(WorkflowError, "outline_source_unverified"):
            self.plan(supplied={"outline": [{"heading": "所谓爆款", "source_ids": ["hot-clue"]}]})
        evidence = copy.deepcopy(self.evidence)
        for s in evidence:
            s["verified"] = False
        plan = build_editorial_plan(self.topic, evidence, now=NOW)
        self.assertFalse(plan["ready_for_draft"])

    def test_unknown_persona_fields_and_secrets_are_rejected(self):
        for supplied, code in (({"persona": "iLang"}, "invalid_editorial_plan"),
                               ({"angle": "api_key=secret"}, "credential_like_input")):
            with self.subTest(code=code), self.assertRaisesRegex(WorkflowError, code):
                self.plan(supplied=supplied)

    def test_markers_in_all_editorial_surfaces_block(self):
        for change in ({"title": "[📝补一个数字]"}, {"abstract": "{{真实统计}}"},
                       {"pending_items": [{"id": "test", "resolved": False}]},
                       {"sections": [{"paragraphs": ["TODO"]}]},
                       {"assets": [{"alt": "[🖼待补]"}]},
                       {"editorial_plan": {"ready_for_draft": False, "pending_items": []}}):
            with self.subTest(change=change):
                self.assertTrue(pending_content(change))
        self.assertFalse(pending_content({"sources": [{"excerpt": "TODO quoted as source text"}]}))

    def test_writer_placeholder_response_cannot_reach_independent_review_or_upload(self):
        original = self.client.complete
        def pending(request):
            result = original(request)
            if request["stage"] == "writer":
                value = json.loads(result["content"])
                value["sections"][0]["paragraphs"][0] += " [💬待补真实引语]"
                result["content"] = canonical(value)
            return result
        with patch.object(self.client, "complete", side_effect=pending):
            with self.assertRaisesRegex(WorkflowError, "unresolved_content_placeholder"):
                propose_article(self.topic, self.evidence, self.packet["assets"], self.client, cfg=settings(), now=NOW)
        self.assertEqual(len(self.client.calls), 1)

    def test_pending_article_never_enters_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            article = fixture(root)
            article["sections"][0]["paragraphs"].append("【待补实际数据】")
            work = Workflow(root / "wc.db", config(), clock=lambda: NOW)
            try:
                row = work.prepare(article, root, root / "preview")
                self.assertEqual(row["state"], "review_failed")
                self.assertIn("unresolved_content_placeholder", row["review"]["blockers"])
                self.assertIsNone(row["preview"])
                self.assertIsNone(row["approval"])
                self.assertEqual(work.store.db.execute("SELECT count(*) FROM wc_operations").fetchone()[0], 0)
            finally:
                work.close()

    def test_plan_cli_is_zero_state_and_reports_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, state = root / "packet.json", root / "never-created.db"
            source.write_text(canonical({**self.packet, "evidence": []}))
            out = io.StringIO()
            with patch("wechat_studio.cli.Workflow", side_effect=AssertionError("no state required")), \
                    contextlib.redirect_stdout(out):
                code = main(["--state", str(state), "editorial-plan", "--input", str(source)])
            self.assertEqual(code, 3)
            self.assertFalse(json.loads(out.getvalue())["ready_for_draft"])
            self.assertFalse(state.exists())

    def test_pending_plan_reserves_nothing_and_changed_plan_cannot_reuse_a_job(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = Workflow(root / "wc.db", clock=lambda: NOW)
            base = Path("examples/wechat")
            try:
                pending = {"pending_items": [{"id": "missing", "kind": "data", "description": "核对统计或删去相关数字。"}]}
                with self.assertRaisesRegex(WorkflowError, "editorial_material_pending"):
                    generate_topic(work, self.topic, self.evidence, self.packet["assets"], base,
                                   root / "preview", client=self.client, editorial_plan=pending)
                self.assertEqual(work.store.db.execute("SELECT count(*) FROM wc_generation_jobs").fetchone()[0], 0)
                self.assertEqual(work.store.costs()["calls"], [])
                ready = {"target_reader": "接入工具的开发者"}
                result = generate_topic(work, self.topic, self.evidence, self.packet["assets"], base,
                                        root / "preview", client=self.client, editorial_plan=ready)
                self.assertEqual(result["state"], "awaiting_approval")
                self.assertEqual(result["editorial_plan"]["target_reader"], ready["target_reader"])
                before = len(self.client.calls)
                generate_topic(work, self.topic, self.evidence, self.packet["assets"], base,
                               root / "preview", client=self.client, editorial_plan=ready)
                self.assertEqual(len(self.client.calls), before)
                with self.assertRaisesRegex(WorkflowError, "generation_input_conflict"):
                    generate_topic(work, self.topic, self.evidence, self.packet["assets"], base,
                        root / "preview", client=self.client, editorial_plan={"target_reader": "另一类读者"})
                self.assertEqual(len(self.client.calls), before)
            finally:
                work.close()

    def test_dry_run_does_not_construct_adapter_or_consume_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = Workflow(root / "wc.db", config(), clock=lambda: NOW)
            try:
                row = work.prepare(fixture(root), root, root / "preview")
                before = work.store.costs()
                with patch.object(work, "_adapter", side_effect=AssertionError("dry-run must be local")):
                    plan = work.draft_plan(row["id"])
                self.assertTrue(plan["human_approval_required"])
                self.assertTrue(plan["dry_run"])
                self.assertEqual(plan["delivery_writes"], 0)
                self.assertEqual(work.store.costs(), before)
                self.assertEqual(work.store.get(row["id"])["state"], "awaiting_approval")
            finally:
                work.close()

    def test_rule_recheck_invalidates_old_approval_and_never_resets_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = Workflow(root / "wc.db", config(upload_enabled=True), clock=lambda: NOW)
            try:
                row = work.prepare(fixture(root), root, root / "preview")
                work.approve(row["id"], "独立终审", {k: True for k in CHECKLIST})
                with patch.object(work, "_adapter", side_effect=AssertionError("local recheck only")):
                    checked = work.recheck(row["id"])
                self.assertEqual(checked["state"], "awaiting_approval")
                self.assertIsNone(checked["approval"])
                work.approve(row["id"], "重新独立终审", {k: True for k in CHECKLIST})
                self.assertEqual(work.upload(row["id"], confirmed=True)["state"], "draft_uploaded")
                with self.assertRaisesRegex(WorkflowError, "recheck_delivery_history_forbidden"):
                    work.recheck(row["id"])
            finally:
                work.close()


if __name__ == "__main__":
    unittest.main()
