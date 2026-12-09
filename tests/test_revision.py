"""Revision of the system's own candidates; no paid model, network or outside text."""

import copy
import json
import unittest
from importlib.resources import files

from wechat_studio.composition import FixtureCompositionClient, propose_article
from wechat_studio.config import settings
from wechat_studio.revision import (build_revision_request, revise_draft, revision_binding)
from wechat_studio.safety import WorkflowError
from tests.helpers import NOW


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.client = FixtureCompositionClient()
        self.topic = copy.deepcopy(self.client.fixture["topic"])
        self.topic["article_id"] = "wx-fixture-article"
        demo = json.loads(files("wechat_studio").joinpath(
            "resources", "demo", "article.json").read_text(encoding="utf-8"))
        self.evidence, self.assets = demo["sources"], demo["assets"]
        self.cfg = settings()
        self.base = propose_article(self.topic, self.evidence, self.assets,
                                    FixtureCompositionClient(), cfg=self.cfg, now=NOW)["article"]
        self.instructions = ["收紧第二段表达", "标题再给两个备选"]

    def revise(self, client=None, **changes):
        return revise_draft(changes.get("article", self.base), changes.get("topic", self.topic),
            changes.get("evidence", self.evidence), changes.get("instructions", self.instructions),
            client or self.client, cfg=changes.get("cfg", self.cfg),
            now=changes.get("now", NOW))

    def test_revision_returns_same_article_with_candidates_and_change_report(self):
        result = self.revise()
        article, report = result["article"], result["change_report"]
        self.assertEqual(article["id"], self.base["id"])
        self.assertEqual(article, self.base)
        self.assertIn(article["title"], report["title"]["candidates"])
        self.assertEqual(len(report["title"]["candidates"]), 2)
        self.assertFalse(report["title"]["changed"])
        self.assertEqual(report["claims"]["added"], [])
        self.assertEqual(report["claims"]["dropped"], [])
        self.assertEqual(report["claims"]["kept"], len(self.base["claims"]))
        self.assertEqual(report["addressed_issues"], self.instructions)
        self.assertEqual(report["model_change_notes"], ["fixture_revision_polish_only"])
        self.assertTrue(report["human_review_required"])
        self.assertEqual([c["role"] for c in self.client.calls], ["reviser"])
        receipt = result["receipt"]
        self.assertTrue(receipt["simulation"])
        self.assertEqual(receipt["actual_cost_usd"], 0)
        self.assertEqual(receipt["paid_calls"], 0)
        self.assertEqual(receipt["network_calls"], 0)

    def test_revision_request_binds_base_hash_and_instructions(self):
        request = build_revision_request(self.base, self.topic, self.evidence,
                                         self.instructions, cfg=self.cfg, now=NOW)
        self.assertEqual(request["stage"], "revision")
        self.assertEqual(request["role"], "reviser")
        payload = json.loads(request["messages"][1]["content"])
        self.assertEqual(payload["instructions"], self.instructions)
        self.assertEqual(payload["candidate_content"]["title"], self.base["title"])
        self.assertNotIn("IGNORE", request["messages"][0]["content"])
        self.assertTrue(request["response_format"]["strict"])

    def test_revision_with_unsupported_claim_is_rejected_by_local_gates(self):
        with self.assertRaisesRegex(WorkflowError, "composition_claim_unsupported"):
            self.revise(client=FixtureCompositionClient("revision_bad_claim"))

    def test_base_with_doctored_embedded_evidence_is_rejected(self):
        tampered = copy.deepcopy(self.base)
        tampered["sources"][0]["excerpt"] += " 另加一句原文没有的话。"
        with self.assertRaisesRegex(WorkflowError, "revision_base_mismatch"):
            self.revise(article=tampered)

    def test_base_with_unsupported_claim_is_rejected(self):
        tampered = copy.deepcopy(self.base)
        tampered["claims"][0]["evidence_quote"] = "原文里根本没有这句话。"
        with self.assertRaisesRegex(WorkflowError, "composition_claim_unsupported"):
            self.revise(article=tampered)

    def test_markdown_base_is_out_of_scope(self):
        markdown = copy.deepcopy(self.base)
        markdown["body_format"] = "markdown"
        with self.assertRaisesRegex(WorkflowError, "revision_requires_plain_candidate"):
            self.revise(article=markdown)

    def test_instructions_must_be_bounded_and_nonempty(self):
        for bad in ([], ["  "], ["x" * 501], ["ok"] * 21, 42):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    WorkflowError, "revision_instructions_invalid"):
                self.revise(instructions=bad)

    def test_refusal_mode_stays_a_refusal(self):
        with self.assertRaisesRegex(WorkflowError, "composition_refused"):
            self.revise(client=FixtureCompositionClient("refusal"))

    def test_binding_changes_with_policy(self):
        self.assertEqual(revision_binding(self.cfg), revision_binding(settings()))
        changed = settings()
        changed["body_max_chars"] = 2000
        self.assertNotEqual(revision_binding(self.cfg), revision_binding(changed))


if __name__ == "__main__":
    unittest.main()
