"""Hot-lead drafting and the separate publish gate. No live network."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config
from wechat_studio.adapter import CapabilityUnconfirmed, InvalidPayload, ResultUnknown
from wechat_studio.cli import main, parser
from wechat_studio.composition import REVIEW_CHECKS, generate_draft
from wechat_studio.draft_release import (RELEASE_PATH, ReleaseClient, ReleaseHTTPS,
                                         ReleaseRefused, ReleaseRejected,
                                         build_release_client)
from wechat_studio.editorial import content_hash
from wechat_studio.models import DEFAULT_MOCK_CONNECTION, ChatCompletionsClient, MockChatTransport
from wechat_studio.safety import WorkflowError, canonical
from wechat_studio.studio_flow import cite_lead, rank_leads, run_studio_flow
from wechat_studio.wechat_connection import CAPABILITIES, connection_profile
from wechat_studio.wechat_http import WechatHTTPS
from wechat_studio.wechat_tokens import (CredentialAccountMismatch, InvalidCredentials,
                                         WechatCredentials, account_fingerprint)
from wechat_studio.workflow import Workflow

URL = "https://www.zhihu.com/question/555"
TITLE = "热点摘要怎么用"
EXCERPT = "平台返回的摘要只说明讨论已经出现，不能代替打开原文核对时间、作者和完整表述。" * 3


def report(excerpt=EXCERPT):
    item = {"key": "k", "source": "zhihu", "provider": "tikhub", "source_id": "555",
            "title": TITLE, "url": URL, "author": "测试作者", "excerpt": excerpt,
            "published_at_raw": None, "fetched_at": NOW.isoformat(),
            "rights_status": "unknown", "verified": False, "primary": False,
            "review_status": "pending", "untrusted_source_content": True}
    return {"mode": "live", "provider": "tikhub", "keyword": "人工智能",
            "items": [item], "results": []}


def wire(content):
    return {"id": "mock-flow", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": canonical(content), "refusal": None}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 200, "total_tokens": 600}}


def writer_for(topic, evidence):
    return {"topic_id": topic["topic_id"], "category": "ai_tools",
            "title": "热点不能直接当事实", "abstract": "用平台摘要组织一篇待审核的公众号说明。",
            "sections": [{"heading": "摘要只是线索", "paragraphs": [
                TITLE + "。读者看到的是重新组织后的说明，主张只引用平台摘要里的原句。"
                + EXCERPT[:24]]}],
            "claims": [{"text": "平台摘要说明讨论已经出现。", "source_ids": ["lead"],
                        "evidence_quote": evidence[0]["excerpt"][:24]}],
            "source_ids": ["lead"], "ai_assisted": True, "originality_declaration": False}


class StudioFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = Workflow(self.root / "state.sqlite3", config(), clock=lambda: NOW)
        self.addCleanup(self.work.close)

    def client(self, *contents):
        return ChatCompletionsClient(
            DEFAULT_MOCK_CONNECTION, MockChatTransport([wire(item) for item in contents]))

    def test_ranking_stops_before_any_model_call(self):
        result = run_studio_flow(self.work, report(), output_dir=self.root / "out")
        self.assertEqual(result["state"], "leads_ready")
        self.assertEqual(result["usable"], 1)
        self.assertEqual(result["publications"], 0)
        self.assertFalse((self.root / "out" / "cover.png").exists())

    def test_short_excerpt_is_not_cited(self):
        result = run_studio_flow(self.work, report("太短"), output_dir=self.root / "out",
                                 cite_lead_ok=True, client=self.client({}))
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "no_citable_hot_lead")

    def test_rank_leads_skips_non_string_fields_instead_of_crashing(self):
        # Regression: a non-string title used to be sliced before its type
        # check, leaking TypeError/KeyError out of the ranking pass.
        malformed = [
            ({"url": "http://example.com/a", "title": 123, "excerpt": EXCERPT,
              "source": "wechat"}, "missing_https_url"),
            ({"url": None, "title": {"a": 1}, "excerpt": EXCERPT,
              "source": "wechat"}, "missing_https_url"),
            ({"url": URL, "title": ["ab"], "excerpt": EXCERPT,
              "source": "zhihu"}, "lead_title_invalid"),
            ({"url": URL, "title": TITLE, "excerpt": 12345,
              "source": "zhihu"}, "lead_excerpt_too_short"),
            ({"url": URL, "title": TITLE, "excerpt": EXCERPT,
              "source": "nope"}, "unsupported_source"),
            ("not-a-row", "invalid_item"),
        ]
        for item, reason in malformed:
            with self.subTest(item=item):
                usable, skipped = rank_leads(
                    {"provider": "tikhub", "items": [item]})
                self.assertEqual(usable, [])
                self.assertEqual([row["reason"] for row in skipped], [reason])
        mixed = {"provider": "tikhub",
                 "items": [malformed[0][0], report()["items"][0]]}
        usable, skipped = rank_leads(mixed)
        self.assertEqual([row["url"] for row in usable], [URL])
        self.assertEqual([row["reason"] for row in skipped], ["missing_https_url"])
        result = run_studio_flow(self.work, mixed, output_dir=self.root / "out")
        self.assertEqual(result["state"], "leads_ready")
        self.assertEqual(result["usable"], 1)

    def test_cite_lead_rejects_malformed_items_with_workflow_errors(self):
        good = report()["items"][0]
        cases = [
            ("not-a-dict", "invalid_source_url"),
            ({key: value for key, value in good.items() if key != "url"},
             "invalid_source_url"),
            ({**good, "title": 123}, "lead_title_invalid"),
            ({**good, "title": "  "}, "lead_title_invalid"),
            ({**good, "excerpt": 12345}, "lead_excerpt_too_short"),
            ({**good, "excerpt": "词 " * 10}, "lead_excerpt_too_short"),
            ({key: value for key, value in good.items() if key != "source"},
             "unsupported_source"),
            ({**good, "source": "nope"}, "unsupported_source"),
        ]
        for item, code in cases:
            with self.subTest(item=item):
                with self.assertRaisesRegex(WorkflowError, code):
                    cite_lead(item, category="ai_tools", now=NOW)
        topic, _evidence = cite_lead(good, category="ai_tools", now=NOW)
        self.assertEqual(topic["title"], TITLE)

    def test_rank_and_cite_share_title_and_excerpt_yardsticks(self):
        # Regression: rank admitted rows cite_lead then refused (excerpt
        # measured before whitespace normalization, no upper bound, title
        # term unchecked), aborting the flow instead of skipping the row.
        spaced = "词  " * 40  # 118 chars stripped, 79 normalized
        cases = [
            ({"url": URL, "title": TITLE, "excerpt": spaced, "source": "zhihu"},
             "lead_excerpt_too_short"),
            ({"url": URL, "title": TITLE, "excerpt": "词 " * 6001, "source": "zhihu"},
             "lead_excerpt_too_long"),
            ({"url": URL, "title": "a            bbbb", "excerpt": EXCERPT,
              "source": "zhihu"}, "lead_title_invalid"),
        ]
        for item, reason in cases:
            with self.subTest(reason=reason):
                usable, skipped = rank_leads({"provider": "tikhub", "items": [item]})
                self.assertEqual(usable, [])
                self.assertEqual([row["reason"] for row in skipped], [reason])
                with self.assertRaisesRegex(WorkflowError, reason):
                    cite_lead(item, category="ai_tools", now=NOW)
        mixed = {"provider": "tikhub", "items": [cases[0][0], report()["items"][0]]}
        result = run_studio_flow(self.work, mixed, output_dir=self.root / "out")
        self.assertEqual(result["state"], "leads_ready")
        self.assertEqual(result["usable"], 1)

    def _compose_with(self, topic, outcomes, simulation=False, calls=None):
        # outcomes: WorkflowError codes to raise, then a drafted payload.
        # Pass calls=[] to inspect attempts even when _compose raises.
        from types import SimpleNamespace

        from wechat_studio.studio_flow import _compose

        if calls is None:
            calls = []
        reviews = []

        def fake_generate(candidate, evidence, assets, client, cfg=None, now=None):
            calls.append(candidate)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, str):
                raise WorkflowError(outcome)
            return outcome

        def fake_review(article, candidate, evidence, client, cfg=None, now=None):
            reviews.append(candidate)
            return {"passed": True}

        with patch("wechat_studio.studio_flow.generate_draft", fake_generate), \
                patch("wechat_studio.studio_flow.independent_review", fake_review):
            result = _compose(topic, [], [], SimpleNamespace(simulation=simulation),
                              {}, NOW)
        return result, calls, reviews

    def test_compose_live_retry_keeps_rewrite_note_within_brief_limit(self):
        # Regression: the retry appended its rewrite note and then sliced
        # to 3000, so a full-length brief (cite_lead truncates to 3000)
        # retried byte-identical with the note and error code cut off.
        drafted = {"article": {"id": "a1"}}
        topic = {"topic_id": "t1", "brief": "词" * 3000}
        (result, reviewed), calls, reviews = self._compose_with(
            topic, ["composition_quality_insufficient", drafted])
        self.assertEqual(result, drafted)
        self.assertTrue(reviewed["passed"])
        self.assertEqual(len(calls), 2)
        retry_brief = calls[1]["brief"]
        self.assertEqual(len(retry_brief), 3000)
        self.assertTrue(retry_brief.startswith("词" * 100))
        self.assertTrue(retry_brief.endswith(
            "\n上一稿未通过本地校验：composition_quality_insufficient"
            "。请按字数、标题长度和原文短摘重写。"))
        self.assertNotEqual(retry_brief, topic["brief"])
        self.assertEqual(topic["brief"], "词" * 3000)
        self.assertEqual(reviews, [topic])

    def test_compose_live_retry_accepts_summary_only_topic(self):
        # Regression: composition._topic accepts summary as the brief,
        # but the retry read topic["brief"] and leaked a bare KeyError.
        drafted = {"article": {"id": "a1"}}
        topic = {"topic_id": "t2", "summary": "摘要简报"}
        _result, calls, _reviews = self._compose_with(
            topic, ["composition_topic_mismatch", drafted])
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1]["brief"].startswith("摘要简报\n上一稿未通过本地校验："))
        self.assertIn("composition_topic_mismatch", calls[1]["brief"])
        self.assertNotIn("brief", topic)

    def test_compose_retries_only_live_retryable_errors_once(self):
        drafted = {"article": {"id": "a1"}}
        topic = {"topic_id": "t3", "brief": "简报"}
        calls = []
        with self.assertRaisesRegex(WorkflowError, "composition_quality_insufficient"):
            self._compose_with(topic, ["composition_quality_insufficient", drafted],
                               simulation=True, calls=calls)
        self.assertEqual(len(calls), 1)
        calls = []
        with self.assertRaisesRegex(WorkflowError, "composition_topic_invalid"):
            self._compose_with(topic, ["composition_topic_invalid", drafted],
                               calls=calls)
        self.assertEqual(len(calls), 1)
        calls = []
        with self.assertRaisesRegex(WorkflowError, "composition_claim_unsupported"):
            self._compose_with(topic, ["composition_claim_unsupported",
                                       "composition_claim_unsupported", drafted],
                               calls=calls)
        self.assertEqual(len(calls), 2)

    def test_cover_errors_are_workflow_errors_not_bare_os_errors(self):
        from wechat_studio.studio_flow import _cover
        for cover_path in (self.root / "missing.png", self.root):
            with self.subTest(cover_path=cover_path):
                with self.assertRaisesRegex(WorkflowError, "cover_input_unreadable"):
                    _cover(self.root / "out", cover_path, title=TITLE)
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaisesRegex(WorkflowError, "cover_output_unwritable"):
            _cover(blocker, None, title=TITLE)
        path = self.root / "report.json"
        path.write_text(json.dumps(report()), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--state", str(self.root / "cli.sqlite3"), "flow",
                         "--from-report", str(path), "--cite-lead", "--offline-writer",
                         "--cover", str(self.root / "missing.png"),
                         "--output", str(self.root / "cli-out")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue()), {"error": "cover_input_unreadable"})

    def test_flow_live_without_wechat_connection_names_the_missing_input(self):
        # Regression: the live branch passed a missing --wechat-connection
        # straight to load_json(None), surfacing a bare "invalid_path"
        # instead of the connection-required code the other live commands
        # (daily-drafts, sync-articles) already report.
        path = self.root / "report.json"
        path.write_text(json.dumps(report()), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--state", str(self.root / "cli-live.sqlite3"), "flow",
                         "--from-report", str(path), "--offline-writer",
                         "--output", str(self.root / "cli-live-out"),
                         "--confirm-upload", "--allow-live",
                         "--credentials-file", str(self.root / "credentials.json")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue()),
                         {"error": "wechat_connection_required"})

    def test_draft_only_flow_auto_approves_and_uploads_without_a_reviewer(self):
        # Regression: after the draft-only auto-approval the flow fell into
        # the manual-approval branch, so it always stopped before upload
        # (independent_reviewer_required, or not_awaiting_approval when a
        # reviewer was given) and left an orphan "approved" row.
        for reviewer in (None, "审核编辑"):
            with self.subTest(reviewer=reviewer):
                work = Workflow(self.root / f"draft-only-{reviewer}.sqlite3",
                                config(draft_only_auto_approve=True), clock=lambda: NOW)
                self.addCleanup(work.close)
                result = run_studio_flow(
                    work, report(), output_dir=self.root / f"out-{reviewer}",
                    cite_lead_ok=True, offline_writer=True, confirm_upload=True,
                    reviewer=reviewer)
                self.assertEqual(result["state"], "draft_uploaded", result)
                self.assertEqual(result["publications"], 0)
                self.assertEqual(result["mass_sends"], 0)
                self.assertEqual(result["release_status"], "skipped")
                approve = [step for step in result["steps"] if step["name"] == "approve"]
                self.assertEqual(len(approve), 1)
                self.assertTrue(approve[0]["auto"])
                rows = work.store.all()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["state"], "draft_uploaded")
                self.assertEqual(rows[0]["approval"]["reviewer"], "草稿箱自动审核")
                self.assertTrue(
                    (self.root / f"out-{reviewer}" / "export" / "delivery.json").is_file())

    def test_cited_lead_reaches_approval_and_mock_upload_does_not_publish(self):
        topic, evidence = cite_lead(report()["items"][0], category="ai_tools", now=NOW)
        written = writer_for(topic, evidence)
        probe = self.client(written)
        from wechat_studio.studio_flow import _cover
        article = generate_draft(
            topic, evidence, [_cover(self.root / "probe", None, title=topic["title"])],
            probe, cfg=self.work.cfg, now=NOW)["article"]
        review = {"topic_id": topic["topic_id"], "article_hash": content_hash(article),
                  "verdict": "pass", "checks": {key: True for key in REVIEW_CHECKS},
                  "claim_checks": [{"index": 0, "supported": True}], "issues": [],
                  "human_review_required": True}
        calls = []
        result = run_studio_flow(
            self.work, report(), output_dir=self.root / "out", cite_lead_ok=True,
            client=self.client(written, review), reviewer="审核编辑",
            confirm_content=True, ack_manual_flags=True, confirm_upload=True,
            confirm_release=True, release_factory=lambda: calls.append("release"))
        self.assertEqual(calls, [])
        self.assertEqual(result["state"], "draft_uploaded")
        self.assertEqual(result["release_status"], "not_sent")
        self.assertEqual(result["release_reason"], "simulation_draft_exported")
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["mass_sends"], 0)
        self.assertEqual(result["writer"], "recorded_responses")
        self.assertTrue((self.root / "out" / "export" / "article.json").is_file())
        self.assertTrue((self.root / "out" / "export" / "delivery.json").is_file())
        rows = self.work.store.all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "draft_uploaded")
        self.assertIn("platform_snippet_not_independently_fetched",
                      rows[0]["review"]["manual_flags"])
        self.assertTrue(rows[0]["receipt"]["simulation"])
        self.assertEqual(rows[0]["article"]["title"], TITLE)
        self.assertNotIn("不能直接当事实", rows[0]["article"]["title"])

    def test_draft_only_policy_refuses_release_without_calling_factory(self):
        self.work.cfg["draft_only_auto_approve"] = True
        calls = []
        with self.assertRaisesRegex(WorkflowError, "release_disabled_by_draft_only_policy"):
            run_studio_flow(self.work, report(), output_dir=self.root / "out",
                            cite_lead_ok=True, confirm_release=True,
                            release_factory=lambda: calls.append("release"))
        self.assertEqual(calls, [])
        self.assertEqual(self.work.store.all(), [])

    def test_publish_command_stays_unavailable(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            parser().parse_args(["publish"])
        self.assertEqual(error.exception.code, 2)

    def test_release_before_upload_still_refuses(self):
        topic, evidence = cite_lead(report()["items"][0], category="ai_tools", now=NOW)
        written = writer_for(topic, evidence)
        probe = self.client(written)
        from wechat_studio.studio_flow import _cover
        article = generate_draft(
            topic, evidence, [_cover(self.root / "probe", None, title=topic["title"])],
            probe, cfg=self.work.cfg, now=NOW)["article"]
        review = {"topic_id": topic["topic_id"], "article_hash": content_hash(article),
                  "verdict": "pass", "checks": {key: True for key in REVIEW_CHECKS},
                  "claim_checks": [{"index": 0, "supported": True}], "issues": [],
                  "human_review_required": True}
        with self.assertRaisesRegex(WorkflowError, "release_requires_live_draft"):
            run_studio_flow(
                self.work, report(), output_dir=self.root / "out", cite_lead_ok=True,
                client=self.client(written, review), reviewer="审核编辑",
                confirm_content=True, ack_manual_flags=True, confirm_release=True)

    def test_cli_offline_writer_exports_simulated_draft(self):
        root = Path(__file__).resolve().parents[1]
        out = io.StringIO()
        output = self.root / "e2e-out"
        with redirect_stdout(out):
            code = main(["--config", str(root / "config" / "wechat.json"),
                         "--state", str(self.root / "e2e.sqlite3"), "flow",
                         "--from-report", str(root / "examples" / "wechat" / "hot-lead.tikhub.json"),
                         "--cite-lead", "--offline-writer", "--reviewer", "流程审核",
                         "--confirm-content", "--ack-manual-flags", "--confirm-upload",
                         "--confirm-release", "--output", str(output)])
        self.assertEqual(code, 0, out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["state"], "draft_uploaded")
        self.assertEqual(result["writer"], "offline_template")
        self.assertEqual(result["release_status"], "not_sent")
        self.assertEqual(result["release_reason"], "simulation_draft_exported")
        self.assertEqual(result["publications"], 0)
        self.assertEqual(result["mass_sends"], 0)
        self.assertEqual(result["usable"], 1)
        self.assertEqual([step["name"] for step in result["steps"]],
                         ["rank", "cite", "compose", "rule_review", "approve", "upload",
                          "release", "export"])
        self.assertTrue((output / "export" / "article.json").is_file())
        self.assertTrue((output / "export" / "preview.html").is_file())
        self.assertTrue((output / "export" / "body.html").is_file())
        self.assertTrue((output / "export" / "delivery.json").is_file())
        self.assertTrue((output / "flow-result.json").is_file())
        delivery = json.loads((output / "export" / "delivery.json").read_text(encoding="utf-8"))
        self.assertTrue(delivery["simulation"])
        self.assertEqual(delivery["publications"], 0)
        self.assertRegex(delivery["receipt"]["media_id"], r"mock-draft-[a-f0-9]{32}")
        article = json.loads((output / "export" / "article.json").read_text(encoding="utf-8"))
        self.assertEqual(article["title"], "人工智能摘要怎么读")
        self.assertNotIn("不能直接当事实", article["title"])

    def test_offline_writer_supports_large_body_limits(self):
        # Regression: config allows body_min_chars up to 5000, but the offline
        # template chunked its body into fixed 500-char paragraphs, so any
        # minimum above ~4000 exceeded the schema's 8-paragraph cap and the
        # offline writer always failed composition_quality_insufficient.
        work = Workflow(self.root / "large.sqlite3",
                        config(body_min_chars=4500, body_max_chars=6000),
                        clock=lambda: NOW)
        self.addCleanup(work.close)
        result = run_studio_flow(work, report(), output_dir=self.root / "large-out",
                                 cite_lead_ok=True, offline_writer=True)
        self.assertEqual(result["state"], "awaiting_approval")
        self.assertEqual(result["writer"], "offline_template")
        review = next(step for step in result["steps"] if step["name"] == "rule_review")
        self.assertTrue(4500 <= review["body_chars"] <= 6000)

    def test_offline_writer_conflicts_with_live_model(self):
        path = self.root / "report.json"
        path.write_text(json.dumps(report()), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--state", str(self.root / "cli.sqlite3"), "flow",
                         "--from-report", str(path), "--cite-lead", "--offline-writer",
                         "--responses", str(self.root / "unused-responses.json"),
                         "--output", str(self.root / "cli-out")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"], "flow_writer_conflict")

    def test_cli_connection_without_responses_is_refused(self):
        # Regression: flow silently ignored --connection given without
        # --responses (help says it only works with --responses), unlike
        # chain/compose/revise which refuse with this error code.
        path = self.root / "report.json"
        path.write_text(json.dumps(report()), encoding="utf-8")
        for extra in ([], ["--cite-lead", "--offline-writer"]):
            with self.subTest(extra=extra):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--state", str(self.root / "cli.sqlite3"), "flow",
                                 "--from-report", str(path), *extra,
                                 "--connection", str(self.root / "unused-profile.json"),
                                 "--output", str(self.root / "cli-out")])
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out.getvalue())["error"],
                                 "mock_model_responses_required")
                self.assertFalse((self.root / "cli-out").exists())

    def test_cli_lists_leads_without_a_model(self):
        path = self.root / "report.json"
        path.write_text(json.dumps(report()), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--state", str(self.root / "cli.sqlite3"), "flow",
                         "--from-report", str(path), "--output", str(self.root / "cli-out")])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["state"], "leads_ready")

    def test_release_transport_rejects_mass_send_before_dns(self):
        fingerprint = account_fingerprint("MEMORY_ONLY_APP_ID")
        draft = WechatHTTPS(fingerprint, allow_network=True)
        release = ReleaseHTTPS(fingerprint, allow_network=True)
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            with self.assertRaises(InvalidPayload):
                draft.request("POST", RELEASE_PATH, query={"access_token": "A" * 16}, json={})
            with self.assertRaises(InvalidPayload):
                release.request("POST", "/cgi-bin/message/mass/sendall",
                                query={"access_token": "A" * 16}, json={})
            with self.assertRaises(CapabilityUnconfirmed):
                ReleaseHTTPS(fingerprint, allow_network=False).request(
                    "POST", RELEASE_PATH, query={"access_token": "A" * 16},
                    json={"media_id": "draft-1"})
        dns.assert_not_called()

    def test_submit_draft_sends_one_publish_and_no_broadcast(self):
        seen = {}

        class Transport:
            def request(self, method, path, *, query=None, json=None, body=None, headers=None):
                seen["method"] = method
                seen["path"] = path
                seen["body"] = json
                seen["query_has_token"] = "access_token" in query
                return {"errcode": 0, "publish_id": 10001}

        class Tokens:
            def get_token(self):
                return "A" * 24

        result = ReleaseClient(Transport(), Tokens()).submit_draft("draft-10001")
        self.assertEqual(seen["path"], RELEASE_PATH)
        self.assertEqual(seen["body"], {"media_id": "draft-10001"})
        self.assertEqual(result["publish_id"], "10001")
        self.assertFalse(result["mass_send"])
        self.assertNotIn("access_token", result)

    def test_release_client_is_not_built_without_opt_in(self):
        called = []
        with self.assertRaises(ReleaseRefused):
            build_release_client({}, lambda: called.append("provider"), allow_live=False,
                                 confirm=False, transport_factory=lambda _fp: called.append("net"))
        self.assertEqual(called, [])

    def _release_client(self, response=None, error=None):
        transport_calls = []
        token_calls = []

        class Transport:
            def request(self, method, path, *, query=None, json=None, body=None,
                        headers=None):
                transport_calls.append(path)
                if error is not None:
                    raise error
                return response

        class Tokens:
            def get_token(self):
                token_calls.append("token")
                return "A" * 24

        return ReleaseClient(Transport(), Tokens()), transport_calls, token_calls

    def test_submit_draft_rejects_bad_media_id_before_token_or_network(self):
        client, transport_calls, token_calls = self._release_client(
            {"errcode": 0, "publish_id": 1})
        for media_id in ("", "a b", "https://example.invalid/x", "x" * 513, 123, None):
            with self.subTest(media_id=media_id):
                with self.assertRaises(InvalidPayload):
                    client.submit_draft(media_id)
        self.assertEqual(token_calls, [])
        self.assertEqual(transport_calls, [])

    def test_submit_draft_ambiguous_outcomes_are_result_unknown_and_never_retried(self):
        ambiguous = ("not-a-dict", {"errcode": "0", "publish_id": 1},
                     {"errcode": True, "publish_id": 1}, {"errcode": 0},
                     {"errcode": 0, "publish_id": 0}, {"errcode": 0, "publish_id": -3},
                     {"errcode": 0, "publish_id": True},
                     {"errcode": 0, "publish_id": "bad id!"},
                     {"errcode": 0, "publish_id": "x" * 65})
        for response in ambiguous:
            with self.subTest(response=response):
                client, transport_calls, _ = self._release_client(response)
                with self.assertRaises(ResultUnknown):
                    client.submit_draft("draft-1")
                self.assertEqual(len(transport_calls), 1)
        client, transport_calls, _ = self._release_client(error=RuntimeError("boom"))
        with self.assertRaises(ResultUnknown):
            client.submit_draft("draft-1")
        self.assertEqual(len(transport_calls), 1)

    def test_submit_draft_distinguishes_token_errors_from_rejection(self):
        for code in (40001, 40014, 42001):
            with self.subTest(errcode=code):
                client, transport_calls, _ = self._release_client({"errcode": code})
                with self.assertRaises(ResultUnknown):
                    client.submit_draft("draft-1")
                self.assertEqual(len(transport_calls), 1)
        client, _, _ = self._release_client({"errcode": 45009})
        with self.assertRaises(ReleaseRejected):
            client.submit_draft("draft-1")
        client, _, _ = self._release_client(error=InvalidPayload())
        with self.assertRaises(InvalidPayload):
            client.submit_draft("draft-1")

    def test_release_transport_validates_the_single_publish_shape(self):
        release = ReleaseHTTPS(account_fingerprint("MEMORY_ONLY_APP_ID"),
                               allow_network=True)
        valid = {"method": "POST", "path": RELEASE_PATH,
                 "query": {"access_token": "A" * 16}, "json": {"media_id": "draft-1"}}
        refused = ({**valid, "method": "GET"}, {**valid, "path": "/cgi-bin/draft/add"},
                   {**valid, "query": {"access_token": "A" * 16, "extra": "1"}},
                   {**valid, "query": {}}, {**valid, "query": {"access_token": "a b"}},
                   {**valid, "query": {"access_token": ""}}, {**valid, "body": b"x"},
                   {**valid, "headers": {"X-Test": "1"}},
                   {**valid, "json": {"media_id": "draft-1", "extra": 1}},
                   {**valid, "json": {}}, {**valid, "json": {"media_id": "bad id"}},
                   {**valid, "json": "draft-1"})
        with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
            for kwargs in refused:
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(InvalidPayload):
                        release.request(**kwargs)
        dns.assert_not_called()

    def test_release_transport_dispatches_only_the_publish_target(self):
        release = ReleaseHTTPS(account_fingerprint("MEMORY_ONLY_APP_ID"),
                               allow_network=True)
        seen = {}

        def dispatch(path, target, data, content_type):
            seen.update(path=path, target=target, data=data, content_type=content_type)
            return {"errcode": 0}

        release._dispatch = dispatch
        release.request("POST", RELEASE_PATH, query={"access_token": "A" * 16},
                        json={"media_id": "draft-1"})
        self.assertEqual(seen["path"], RELEASE_PATH)
        self.assertEqual(seen["target"], RELEASE_PATH + "?access_token=" + "A" * 16)
        self.assertEqual(json.loads(seen["data"]), {"media_id": "draft-1"})

    def test_release_transport_token_route_keeps_parent_validation(self):
        release = ReleaseHTTPS(account_fingerprint("MEMORY_ONLY_APP_ID"),
                               allow_network=True)
        seen = {}
        release._dispatch = lambda path, target, data, ct: seen.update(
            path=path, data=data) or {"access_token": "A" * 16}
        payload = {"grant_type": "client_credential", "appid": "MEMORY_ONLY_APP_ID",
                   "secret": "synthetic-secret-value", "force_refresh": False}
        release.request("POST", "/cgi-bin/stable_token", json=payload)
        self.assertEqual(seen["path"], "/cgi-bin/stable_token")
        self.assertEqual(json.loads(seen["data"]), payload)
        with self.assertRaises(InvalidPayload):
            release.request("POST", "/cgi-bin/stable_token", json={})

    def _release_profile(self):
        profile = connection_profile()
        profile["account_fingerprint"] = account_fingerprint("MEMORY_ONLY_APP_ID")
        for key in ("account_permissions_confirmed", "api_contract_confirmed",
                    "network_access_confirmed", "credential_access_confirmed"):
            profile[key] = True
        profile["capabilities"] = {key: True for key in CAPABILITIES}
        return profile

    def test_build_release_client_requires_both_opt_ins(self):
        called = []
        provider = lambda: called.append("provider")  # noqa: E731
        for kwargs in ({"allow_live": True, "confirm": False},
                       {"allow_live": False, "confirm": True},
                       {"allow_live": 1, "confirm": True}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ReleaseRefused):
                    build_release_client(self._release_profile(), provider, **kwargs)
        self.assertEqual(called, [])

    def test_build_release_client_credential_and_transport_gates(self):
        profile = self._release_profile()
        gates = {"allow_live": True, "confirm": True}
        with self.assertRaises(InvalidCredentials):
            build_release_client(profile, "not-callable", **gates)
        with self.assertRaises(InvalidCredentials):
            build_release_client(profile, lambda: "not-credentials", **gates)
        other = WechatCredentials("OTHER_APP_ID", "synthetic-secret-value")
        with self.assertRaises(CredentialAccountMismatch):
            build_release_client(profile, lambda: other, **gates)
        credentials = WechatCredentials("MEMORY_ONLY_APP_ID", "synthetic-secret-value")
        with self.assertRaises(ReleaseRefused):
            build_release_client(profile, lambda: credentials,
                                 transport_factory=lambda _fp: object(), **gates)

        def tampered(fingerprint):
            transport = ReleaseHTTPS(fingerprint, allow_network=True)
            transport.simulation = True
            return transport

        with self.assertRaises(ReleaseRefused):
            build_release_client(profile, lambda: credentials,
                                 transport_factory=tampered, **gates)
        foreign = lambda _fp: ReleaseHTTPS(account_fingerprint("OTHER_APP_ID"),  # noqa: E731
                                           allow_network=True)
        with self.assertRaises(CredentialAccountMismatch):
            build_release_client(profile, lambda: credentials,
                                 transport_factory=foreign, **gates)

    def test_build_release_client_happy_path_performs_no_io(self):
        credentials = WechatCredentials("MEMORY_ONLY_APP_ID", "synthetic-secret-value")
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            client = build_release_client(
                self._release_profile(), lambda: credentials,
                allow_live=True, confirm=True,
                transport_factory=lambda fp: ReleaseHTTPS(fp, allow_network=True))
        self.assertIsInstance(client, ReleaseClient)


if __name__ == "__main__":
    unittest.main()
