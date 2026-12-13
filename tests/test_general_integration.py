"""Arbitrary-topic contract tests: synthetic evidence and responses, never paid output."""

import copy
import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.cli import main
from wechat_studio.composition import (REVIEW_CHECKS, composition_binding,
                                      generate_draft, independent_review)
from wechat_studio.config import settings
from wechat_studio.editorial import content_hash
from wechat_studio.integration import model_plan
from wechat_studio.models import (ChatCompletionsClient, DEFAULT_MOCK_CONNECTION,
                                  MockChatTransport)
from wechat_studio.pipeline import generate_topic
from wechat_studio.safety import WorkflowError, canonical
from wechat_studio.workflow import Workflow


def packet_and_responses(root, subject="参数设计", category="ai_tools"):
    assets = fixture(root)["assets"]
    source = {"id": "test-document", "title": subject + "演练文档", "publisher": "Synthetic Test Publisher",
        "url": "https://docs.example.com/" + ("parameters" if subject == "参数设计" else "project"),
        "retrieved_at": NOW.isoformat(), "published_at": NOW.isoformat(), "primary": True,
        "verified": True, "origin_id": "synthetic-unit-test-only", "kind": "primary_document",
        "excerpt": "This synthetic unit-test document describes explicit configuration fields. "
                   "The example does not report measured performance, real product updates or user experience."}
    topic = {"topic_id": "parameters" if subject == "参数设计" else "project", "article_id": "wx-general-" +
        ("parameters" if subject == "参数设计" else "project"), "title": subject + "的边界说明",
        "category": category, "brief": "基于合成测试资料检查" + subject + "的结构化撰稿协议。",
        "url": source["url"], "must_cover": [subject], "author": "离线测试作者"}
    writer = {"topic_id": topic["topic_id"], "category": category, "title": subject + "：先明确输入与边界",
        "abstract": "这是一份合成资料驱动的离线协议测试稿，不是产品新闻或效果测试。",
        "sections": [{"heading": subject + "如何组织", "paragraphs": [
            "本稿使用合成测试资料检查" + subject + "的协议。资料描述了显式配置字段；本稿只解释输入和结构边界，不声称做过运行测试，也不报告实际产品效果。",
            "读者在实际使用前需要核对原始文档、适用版本和未知信息。离线模拟能验证字段流转，内容判断仍需编辑与独立审核者完成。"]}],
        "claims": [{"text": "演练资料描述了显式配置字段。", "source_ids": [source["id"]],
                    "evidence_quote": "describes explicit configuration fields"}],
        "source_ids": [source["id"]], "ai_assisted": True, "originality_declaration": False}
    article = {k: copy.deepcopy(v) for k, v in writer.items() if k not in ("topic_id", "source_ids")}
    article.update(id=topic["article_id"], author=topic["author"], sources=[source], assets=assets)
    review = {"topic_id": topic["topic_id"], "article_hash": content_hash(article), "verdict": "pass",
        "checks": {k: True for k in REVIEW_CHECKS}, "claim_checks": [{"index": 0, "supported": True}],
        "issues": [], "human_review_required": True}
    def wire(content, suffix):
        return {"id": "mock-response-" + suffix, "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": canonical(content), "refusal": None}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 200, "total_tokens": 700}}
    return {"topic": topic, "evidence": [source], "assets": assets}, [wire(writer, "writer"), wire(review, "reviewer")]


class GeneralIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.packet, self.responses = packet_and_responses(self.root)
        self.work = Workflow(self.root / "state.sqlite3", config(), clock=lambda: NOW)
        self.addCleanup(self.work.close)

    def client(self, responses=None, connection=None):
        return ChatCompletionsClient(connection or DEFAULT_MOCK_CONNECTION,
                                      MockChatTransport(self.responses if responses is None else responses))

    def generate(self, packet=None, client=None, retry=False):
        p = packet or self.packet
        return generate_topic(self.work, p["topic"], p["evidence"], p["assets"], self.root,
                              self.root / "preview", client=client or self.client(), retry=retry)

    def cli(self, args):
        output = io.StringIO()
        with redirect_stdout(output), patch("wechat_studio.cli.datetime") as clock, \
                patch("wechat_studio.cli.Workflow",
                      side_effect=lambda *a, **k: Workflow(*a, **{**k, "clock": lambda: NOW})):
            clock.now.return_value = NOW
            code = main(args)
        return code, json.loads(output.getvalue())

    def save(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value, ensure_ascii=False))
        return str(path)

    def test_two_unrelated_topics_and_categories_reach_preview_without_fixed_fixture(self):
        self.work.cfg["daily_candidate_limit"] = 2
        for subject, category in (("参数设计", "ai_tools"), ("项目介绍", "project_intro")):
            packet, responses = packet_and_responses(self.root, subject, category)
            client = self.client(responses)
            with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")):
                result = self.generate(packet, client)
            self.assertEqual(result["state"], "awaiting_approval", result)
            self.assertEqual(result["writer_receipt"]["model"], DEFAULT_MOCK_CONNECTION["writer_model"])
            self.assertEqual(result["independent_review"]["receipt"]["model"], DEFAULT_MOCK_CONNECTION["reviewer_model"])
            self.assertTrue(Path(result["preview"]["preview_html"]).is_file())
            self.assertEqual(result["actual_paid_usd"], 0)
            self.assertIsNone(self.work.store.get(result["id"])["approval"])
        self.assertEqual(len(self.work.store.all()), 2)

    def test_mock_usage_is_not_relabelled_as_real_billed_usage(self):
        result = self.generate()
        receipt = result["writer_receipt"]
        self.assertTrue(receipt["simulation"])
        self.assertEqual(receipt["actual_cost_usd"], 0)
        self.assertEqual(receipt["cost_basis"], "synthetic_mock_budget_not_provider_price")
        self.assertEqual((receipt["paid_calls"], receipt["network_calls"]), (0, 0))
        self.assertNotIn(self.packet["evidence"][0]["excerpt"], canonical(receipt))
        self.assertEqual(self.work.store.costs()["actual_paid_usd"], 0)

    def test_generic_responses_do_not_bypass_unverified_evidence_or_x_rights(self):
        for field in ("verified", "scope"):
            changed = copy.deepcopy(self.packet)
            if field == "verified":
                changed["evidence"][0][field] = False
                code = "composition_evidence_insufficient"
            else:
                changed["assets"][0][field] = "x"
                code = "wechat_image_authorization_required"
            client = self.client()
            with self.subTest(field=field), self.assertRaisesRegex(WorkflowError, code):
                self.generate(changed, client)
        self.assertEqual(self.work.store.costs()["calls"], [])

    def test_generic_writer_cannot_change_topic_invent_evidence_or_originality(self):
        for change, code in (({"topic_id": "wrong-topic"}, "composition_topic_mismatch"),
                             ({"source_ids": ["made-up"]}, "composition_source_mismatch"),
                             ({"originality_declaration": True}, "composition_response_invalid")):
            responses = copy.deepcopy(self.responses)
            content = json.loads(responses[0]["choices"][0]["message"]["content"])
            content.update(change)
            responses[0]["choices"][0]["message"]["content"] = canonical(content)
            with self.subTest(code=code), self.assertRaisesRegex(WorkflowError, code):
                generate_draft(self.packet["topic"], self.packet["evidence"], self.packet["assets"],
                               self.client(responses), cfg=self.work.cfg, now=NOW)

    def test_reviewer_article_binding_is_checked_for_arbitrary_topics(self):
        client = self.client()
        draft = generate_draft(self.packet["topic"], self.packet["evidence"], self.packet["assets"],
                               client, cfg=self.work.cfg, now=NOW)["article"]
        responses = copy.deepcopy(self.responses[1:])
        content = json.loads(responses[0]["choices"][0]["message"]["content"])
        content["article_hash"] = "0" * 64
        responses[0]["choices"][0]["message"]["content"] = canonical(content)
        with self.assertRaisesRegex(WorkflowError, "composition_review_binding_invalid"):
            independent_review(draft, self.packet["topic"], self.packet["evidence"],
                               self.client(responses), cfg=self.work.cfg, now=NOW)

    def test_duplicate_task_has_no_new_model_dispatch_and_budget_is_checked_first(self):
        first = self.generate()
        exhausted = self.client([])
        again = self.generate(client=exhausted)
        self.assertEqual(first, again)
        self.assertEqual(len(self.work.store.costs()["calls"]), 4)
        other = Workflow(self.root / "low.sqlite3", config(budget={"per_article_usd": .019}), clock=lambda: NOW)
        try:
            result = generate_topic(other, self.packet["topic"], self.packet["evidence"], self.packet["assets"],
                                    self.root, self.root / "low", client=self.client([]))
            self.assertEqual(result["reason"], "article_budget_exhausted")
        finally:
            other.close()

    def test_changing_model_or_prompt_policy_refuses_old_generation_resume(self):
        self.generate()
        profile = {**DEFAULT_MOCK_CONNECTION, "reviewer_model": "different-reviewer"}
        with self.assertRaisesRegex(WorkflowError, "generation_input_conflict"):
            self.generate(client=self.client(connection=profile))
        self.work.cfg["body_min_chars"] += 1
        with self.assertRaisesRegex(WorkflowError, "generation_input_conflict"):
            self.generate()

    def test_exhausted_reviewer_response_can_resume_without_repeating_writer(self):
        result = self.generate(client=self.client(self.responses[:1]))
        self.assertEqual(result["generation_state"], "failed")
        self.assertEqual(result["reason"], "composition_mock_responses_exhausted")
        result = self.generate(client=self.client(self.responses[1:]), retry=True)
        self.assertEqual(result["state"], "awaiting_approval", result)
        stages = [row["stage"] for row in self.work.store.costs()["calls"]]
        self.assertEqual(stages.count("model_writer_mock"), 1)
        self.assertEqual(stages.count("model_reviewer_mock"), 2)

    def test_connection_plan_has_no_state_network_credentials_or_full_prompts(self):
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            result = model_plan(self.packet, self.work.cfg, now=NOW)
        self.assertFalse(result["ready_for_paid_calls"])
        self.assertIsNone(result["maximum_paid_cost_usd"])
        self.assertIsNone(result["input_tokens"])
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["state_mutations"], 0)
        self.assertNotIn(self.packet["evidence"][0]["excerpt"], canonical(result))
        self.assertEqual(result["composition_binding"], composition_binding(self.client(), self.work.cfg))

    def test_compose_cli_uses_arbitrary_response_file_and_never_connects(self):
        packet, responses = self.save("packet.json", self.packet), self.save("responses.json", self.responses)
        conf = self.save("config.json", config())
        state = self.root / "cli.sqlite3"
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")):
            code, result = self.cli(["--config", conf, "--state", str(state), "compose", "--input", packet,
                                     "--responses", responses, "--output", str(self.root / "cli-preview")])
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "awaiting_approval")
        self.assertEqual(result["actual_wechat_uploads"], 0)

    def test_profile_alone_cannot_enable_a_real_model_or_read_any_credentials(self):
        packet = self.save("packet.json", self.packet)
        profile = self.save("profile.json", DEFAULT_MOCK_CONNECTION)
        code, result = self.cli(["--state", str(self.root / "cli.sqlite3"), "compose", "--input", packet,
                                 "--connection", profile])
        self.assertEqual(code, 2)
        self.assertEqual(result["error"], "mock_model_responses_required")
        with self.assertRaisesRegex(WorkflowError, "live_capability_unconfirmed"):
            settings(overrides={"paid_model_enabled": True})

    def test_model_plan_cli_ignores_state_path_and_saves_only_summary(self):
        packet = self.save("packet.json", self.packet)
        cfg = self.save("config.json", config())
        missing = self.root / "must-not-create" / "state.sqlite3"
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            code, result = self.cli(["--config", cfg, "--state", str(missing), "model-plan", "--input", packet])
        self.assertEqual(code, 0, result)
        self.assertFalse(missing.parent.exists())
        self.assertFalse(result["ready_for_paid_calls"])

    def test_network_flags_do_not_override_default_closed_config(self):
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            for command in (["collect-feeds", "--allow-network"],
                            ["enrich", "--url", "https://docs.example.com/", "--output", str(self.root / "no.json"),
                             "--allow-network"]):
                code, result = self.cli(["--state", str(self.root / "network.sqlite3")] + command)
                self.assertEqual(code, 2, result)
                self.assertEqual(result["error"], "source_network_disabled")

    def test_mock_collection_select_and_enrichment_cli_do_not_verify_the_read(self):
        from wechat_studio.collection import fixture_transport, load_fixture_sources
        state = str(self.root / "sources.sqlite3")
        topic_path, evidence_path = str(self.root / "topic.json"), str(self.root / "retrieved.json")
        specs = self.save("sources.json", load_fixture_sources())
        raw = fixture_transport().responses
        responses = self.save("source-responses.json", {
            url: {**row, "body": row["body"].decode()} for url, row in raw.items()})
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            code, collected = self.cli(["--state", state, "collect-feeds", "--sources", specs, "--responses", responses])
            self.assertEqual(code, 0, collected)
            code, selected = self.cli(["--state", state, "select", "--output", topic_path])
            self.assertEqual(code, 0, selected)
            self.assertIn("source_id", json.loads(Path(topic_path).read_text()))
            code, result = self.cli(["--state", state, "enrich-topic", "--input", topic_path,
                                     "--sources", specs, "--responses", responses, "--output", evidence_path])
        self.assertEqual(code, 0, result)
        self.assertTrue(result["simulation"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["network_calls"], 0)
        self.assertFalse(json.loads(Path(evidence_path).read_text())["verified"])

    def test_enabled_source_config_needs_explicit_flag_and_cannot_mix_live_and_mock(self):
        conf = self.save("source-config.json", {"source_network_enabled": True,
                                               "source_allowed_domains": ["example.com"]})
        args = ["--config", conf, "--state", str(self.root / "sources.sqlite3")]
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            code, result = self.cli(args + ["collect-feeds"])
            self.assertEqual(code, 0, result)
            self.assertTrue(result["simulation"])
            code, result = self.cli(args + ["collect-feeds", "--allow-network"])
            self.assertEqual(code, 2)
            self.assertEqual(result["error"], "explicit_live_source_configuration_required")
            source = self.save("sources.json", [])
            response = self.save("responses.json", {})
            code, result = self.cli(args + ["collect-feeds", "--allow-network", "--sources", source,
                                             "--responses", response])
            self.assertEqual(code, 2)
            self.assertEqual(result["error"], "explicit_live_source_configuration_required")

    def test_all_failed_sources_return_blocked_exit_code(self):
        from wechat_studio.collection import load_fixture_sources
        spec = self.save("sources.json", load_fixture_sources())
        response = self.save("responses.json", {})
        code, result = self.cli(["--state", str(self.root / "sources.sqlite3"), "collect-feeds",
                                 "--sources", spec, "--responses", response])
        self.assertEqual(code, 3)
        self.assertTrue(all(s["status"] == "failed" for s in result["sources"]))


if __name__ == "__main__":
    unittest.main()
