import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests.helpers import NOW, config
from wechat_studio.chain import read_original, run_chain
from wechat_studio.cli import main
from wechat_studio.collection import MockSourceTransport
from wechat_studio.discovery import import_discovery_results
from wechat_studio.models import DEFAULT_MOCK_CONNECTION, ChatCompletionsClient, MockChatTransport
from wechat_studio.safety import WorkflowError, canonical
from wechat_studio.workflow import Workflow

URL = "https://api.zhihu.com/articles/555"
SENTENCE = "链路测试文档说明了显式配置字段的含义与适用边界。"


def report(*urls):
    items = [{"key": "k" + str(i), "source": "zhihu", "provider": "tikhub",
              "source_id": url.rsplit("/", 1)[-1], "title": "知乎文章" + str(i),
              "url": url, "author": "测试作者", "excerpt": "摘要",
              "published_at_raw": None, "fetched_at": NOW.isoformat(),
              "rights_status": "unknown", "verified": False, "primary": False,
              "review_status": "pending", "untrusted_source_content": True}
             for i, url in enumerate(urls)]
    return {"mode": "live", "provider": "tikhub", "keyword": "测试",
            "results": [{"source": "zhihu", "ok": True, "endpoint": "zhihu-search",
                         "fetched_at": NOW.isoformat(),
                         "normalization": {"status": "best_effort", "items": items,
                                           "skipped": 0, "duplicates": 0}}],
            "items": items}


def wire(content, suffix):
    return {"id": "mock-" + suffix, "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": canonical(content), "refusal": None}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 200, "total_tokens": 700}}


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = Workflow(self.root / "state.sqlite3", config(), clock=lambda: NOW)
        self.addCleanup(self.work.close)
        document = {"title": "链路测试文档", "text": SENTENCE + "其余内容只用于填充文档长度。" * 4}
        self.transport = MockSourceTransport(
            {URL: {"body": json.dumps(document, ensure_ascii=False).encode(),
                   "content_type": "application/json"}})

    def prepared_client(self, rep):
        """A writer that correctly cites the enriched document.

        Its claims still cannot pass: the document is not a primary source.
        The reviewer response is never reached, so only the writer is queued.
        """
        import_discovery_results(self.work.store, rep, self.work.cfg)
        row = self.work.store.db.execute(
            "SELECT id, payload FROM wc_topics WHERE payload LIKE ?", ("%" + URL + "%",)).fetchone()
        topic = {"topic_id": row[0], **json.loads(row[1])}
        evidence = read_original(topic, self.transport, now=NOW)
        writer = {"topic_id": topic["topic_id"], "category": "ai_tools",
                  "title": "链路测试：先打通再谈质量",
                  "abstract": "这是一份离线链路测试稿，只验证串联是否成立。",
                  "sections": [{"heading": "链路如何走完", "paragraphs": [
                      "本稿由一键链路在离线模拟下生成：发现报告先导入选题池，再读取原文，最后进入起稿与独立审核。文档说明了显式配置字段的含义与适用边界。",
                      "读者不需要把这份测试稿当作真实内容；它存在的意义只是证明每一步的门禁都被真实走过，而不是被跳过或伪造。"]}],
                  "claims": [{"text": "测试文档说明了显式配置字段。", "source_ids": [evidence["id"]],
                              "evidence_quote": "说明了显式配置字段的含义与适用边界"}],
                  "source_ids": [evidence["id"]], "ai_assisted": True,
                  "originality_declaration": False}
        return ChatCompletionsClient(DEFAULT_MOCK_CONNECTION,
                                     MockChatTransport([wire(writer, "w")]))

    def test_chain_reaches_compose_and_records_the_evidence_gate(self):
        # A single discovered article is not sufficient evidence to draft
        # from (minimum source count, primary-source and plan gates behind
        # it), so the chain must surface the gate's verdict, not invent one.
        rep = report(URL)
        result = run_chain(self.work, rep, transport=self.transport,
                           client=self.prepared_client(rep),
                           output_dir=str(self.root / "out"))
        self.assertEqual(result["state"], "blocked_at_compose")
        self.assertFalse(result["composed"])
        # prepared_client already imported once to learn the ids; the chain's
        # own import is therefore an idempotent duplicate, not a failure.
        self.assertEqual(result["import"]["duplicates_ignored"], 1)
        self.assertEqual(result["attempts"], [])
        self.assertEqual(result["compose_error"], "composition_evidence_insufficient")
        self.assertTrue(result["cover"]["placeholder"])
        self.assertTrue((self.root / "out" / "cover.png").exists())

    def test_chain_blocks_at_enrich_and_records_every_attempt(self):
        rep = report(URL, "https://api.zhihu.com/articles/777")
        result = run_chain(self.work, rep, transport=MockSourceTransport({}),
                           output_dir=str(self.root / "out"))
        self.assertEqual(result["state"], "blocked_at_enrich")
        self.assertFalse(result["composed"])
        self.assertEqual(len(result["attempts"]), 2)
        self.assertTrue(all(a["stage"] == "enrich" for a in result["attempts"]))

    def test_invalid_max_enrich_attempts_rejected_before_any_side_effect(self):
        # 0 would try nothing yet report blocked_at_enrich; a negative cap
        # slices candidates from the end (-1 tried all but the last).
        rep = report(URL, "https://api.zhihu.com/articles/777")
        for bad in (0, -1, -3, True, 1.5, "3", None):
            with self.subTest(max_enrich_attempts=bad):
                out_dir = self.root / ("bad-" + repr(bad))
                with self.assertRaisesRegex(WorkflowError, "^invalid_max_attempts$"):
                    run_chain(self.work, rep, transport=MockSourceTransport({}),
                              output_dir=str(out_dir), max_enrich_attempts=bad)
                self.assertFalse(out_dir.exists())
        rows = self.work.store.db.execute("SELECT COUNT(*) FROM wc_topics").fetchone()
        self.assertEqual(rows[0], 0)

    def test_bad_cover_is_refused_before_any_import(self):
        # A missing/non-PNG cover used to raise a bare OSError (or fail at
        # compose) after the topics were already imported.
        rep = report(URL)
        not_png = self.root / "cover.jpg"
        not_png.write_bytes(b"\xff\xd8\xff\xe0not-a-png")
        cases = [(self.root / "missing.png", "cover_input_unreadable"),
                 (self.root, "cover_input_unreadable"),
                 (not_png, "cover_png_required")]
        for cover_path, code in cases:
            with self.subTest(cover_path=str(cover_path)):
                out_dir = self.root / ("out-" + code + "-" + cover_path.name)
                with self.assertRaisesRegex(WorkflowError, "^" + code + "$"):
                    run_chain(self.work, rep, transport=MockSourceTransport({}),
                              output_dir=str(out_dir), cover_path=str(cover_path))
                self.assertFalse(out_dir.exists())
        blocked = self.root / "blocked-output"
        blocked.write_text("a file, not a directory")
        with self.assertRaisesRegex(WorkflowError, "^cover_output_unwritable$"):
            run_chain(self.work, rep, transport=MockSourceTransport({}),
                      output_dir=str(blocked))
        rows = self.work.store.db.execute("SELECT COUNT(*) FROM wc_topics").fetchone()
        self.assertEqual(rows[0], 0)

    def test_max_enrich_attempts_caps_the_candidates_tried(self):
        rep = report(URL, "https://api.zhihu.com/articles/777")
        result = run_chain(self.work, rep, transport=MockSourceTransport({}),
                           output_dir=str(self.root / "capped"),
                           max_enrich_attempts=1)
        self.assertEqual(result["state"], "blocked_at_enrich")
        self.assertEqual(len(result["attempts"]), 1)

    def test_cli_non_positive_max_attempts_is_refused(self):
        report_path = self.root / "report.json"
        report_path.write_text(json.dumps(report(URL), ensure_ascii=False))
        for bad in ("0", "-1"):
            with self.subTest(max_attempts=bad):
                output = io.StringIO()
                with redirect_stdout(output):
                    code = main(["--state", str(self.root / "cli-bad.sqlite3"),
                                 "chain", "--from-report", str(report_path),
                                 "--output", str(self.root / "o-bad"),
                                 "--max-attempts", bad])
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(output.getvalue()),
                                 {"error": "invalid_max_attempts"})

    def test_cli_keyword_without_live_search_is_refused(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--state", str(self.root / "cli.sqlite3"), "chain",
                         "--keyword", "人工智能", "--output", str(self.root / "o")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())["error"],
                         "chain_live_search_not_enabled")

    def test_cli_cannot_mix_live_network_and_mock_enrich_responses(self):
        # Regression: chain silently preferred the real network and ignored
        # --enrich-responses when both were given; collect-feeds/enrich-topic
        # refuse the same mix via source_transport.
        report_path = self.root / "report.json"
        report_path.write_text(json.dumps(report(URL), ensure_ascii=False))
        cfg_path = self.root / "cfg.json"
        cfg_path.write_text(json.dumps({"source_network_enabled": True,
                                        "source_allowed_domains": ["example.com"]}))
        responses_path = self.root / "enrich.json"
        responses_path.write_text(json.dumps({}))
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--config", str(cfg_path),
                         "--state", str(self.root / "cli-mix.sqlite3"),
                         "chain", "--from-report", str(report_path),
                         "--allow-network",
                         "--enrich-responses", str(responses_path),
                         "--output", str(self.root / "chain-mix-out")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())["error"],
                         "explicit_live_source_configuration_required")
        self.assertFalse((self.root / "chain-mix-out").exists())

    def test_cli_from_report_runs_and_writes_chain_result(self):
        rep = report(URL)
        report_path = self.root / "report.json"
        report_path.write_text(json.dumps(rep, ensure_ascii=False))
        cfg_path = self.root / "cfg.json"
        cfg_path.write_text(json.dumps({"body_min_chars": 20}))
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--state", str(self.root / "cli2.sqlite3"), "--config", str(cfg_path),
                         "chain", "--from-report", str(report_path),
                         "--output", str(self.root / "chain-out")])
        self.assertEqual(code, 0)
        saved = json.loads((self.root / "chain-out" / "chain-result.json").read_text())
        # Fixture transport has no zhihu documents: the chain must stop honestly.
        self.assertEqual(saved["state"], "blocked_at_enrich")
        self.assertTrue((self.root / "chain-out" / "search-report.json").exists())


if __name__ == "__main__":
    unittest.main()
