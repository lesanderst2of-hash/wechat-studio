import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import fixture
from wechat_studio.markdown_import import markdown_plain_text, markdown_to_html
from wechat_studio.safety import WorkflowError


class MarkdownImportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.assets = fixture(self.root)["assets"]
        self.assets[0]["path"] = str(self.root / "cover.png")

    def render(self, text, **options):
        return markdown_to_html(text, assets=self.assets, **options)

    def assert_code(self, code, call, *args, **kwargs):
        with self.assertRaises(WorkflowError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_headings_paragraphs_lists_quotes_and_bold(self):
        text = ("# 工具实践\n\n先说明**问题**，再给出边界。\n\n"
                "- 读取官方资料\n- 核对事实\n\n1. 记录来源\n2. 人工确认\n\n> 不保证效果。")
        result = self.render(text)
        for tag in ("<h1 ", "<strong>问题</strong>", "<ul ", "<ol ", "<blockquote "):
            self.assertIn(tag, result["html"])
        self.assertEqual(result["plain_text"], markdown_plain_text(text))
        self.assertEqual(result["block_count"], 6)
        self.assertEqual(result["links"], [])
        self.assertEqual(result["image_ids"], [])

    def test_soft_lines_join_chinese_and_separate_english_words(self):
        text = "中文第一行\n接在后面。\n\nJSON schema\nvalidation is useful."
        self.assertEqual(markdown_plain_text(text), "中文第一行接在后面。\nJSON schema validation is useful.")

    def test_does_not_force_tables_questions_numbers_or_change_em_dash(self):
        text = "## 一个具体问题\n\n先明确边界——再解释方法。"
        result = self.render(text)
        self.assertIn("边界——再解释", result["html"])
        self.assertNotIn("<table", result["html"])
        self.assertNotIn("？", result["plain_text"])
        self.assertNotIn("1.", result["plain_text"])

    def test_fenced_and_inline_code_are_literal_and_escaped(self):
        text = ("使用 `**literal** [label](javascript:bad)`。\n\n"
                "```python\n  x = '**not bold**'\n\n  print('<script>bad()</script>')\n```"
                "\n\n**这句加粗**。")
        result = self.render(text)
        self.assertIn("**literal** [label](javascript:bad)", result["html"])
        self.assertIn("**not bold**", result["html"])
        self.assertIn("  x =", result["html"])
        self.assertIn("<br><br>", result["html"])
        self.assertIn("white-space:pre-wrap", result["html"])
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", result["html"])
        self.assertNotIn("<script", result["html"])
        self.assertIn("<strong>这句加粗</strong>", result["html"])
        self.assertEqual(result["plain_text"], markdown_plain_text(text))
        self.assertEqual(result["links"], [])

    def test_source_urls_are_preserved_deduplicated_and_escaped(self):
        url = "https://docs.ollama.com/reference/api/chat?mode=one&format=json"
        result = self.render("[**官方说明**](" + url + ")，再看[原文](" + url + ")。")
        self.assertEqual(result["links"], [url])
        self.assertIn('href="' + url.replace("&", "&amp;") + '"', result["html"])
        self.assertIn('rel="noopener noreferrer"', result["html"])
        self.assertEqual(result["plain_text"], "官方说明，再看原文。")

    def test_balanced_parentheses_in_source_link(self):
        url = "https://example.com/reference/format_(schema)"
        result = self.render("[格式](" + url + ")")
        self.assertEqual(result["links"], [url])
        self.assertEqual(result["plain_text"], "格式")

    def test_https_autolink(self):
        result = self.render("参阅 <https://docs.ollama.com/>。")
        self.assertEqual(result["links"], ["https://docs.ollama.com/"])
        self.assertIn('href="https://docs.ollama.com/"', result["html"])

    def test_dangerous_autolink_is_not_treated_as_inert_html(self):
        for url in ("javascript:alert(1)", "data:text/html,evil", "http://example.com/"):
            with self.subTest(url=url):
                self.assert_code("markdown_unsafe_link", self.render, "<" + url + ">")

    def test_dangerous_links_fail_closed(self):
        for url in ("javascript:alert(1)", "data:text/html,evil", "file:///etc/passwd",
                    "http://example.com/", "https://127.0.0.1/", "https://example.com:8443/"):
            with self.subTest(url=url):
                self.assert_code("markdown_unsafe_link", self.render, "[来源](" + url + ")")
        for url in ("https://u:p@example.com/", "https://example.com/?token=secret"):
            with self.subTest(url=url):
                self.assert_code("credential_like_input", self.render, "[来源](" + url + ")")

    def test_raw_html_stays_visible_inert_text(self):
        text = '<script>alert(1)</script><img src="https://evil.example/image" onerror="bad()">'
        result = self.render(text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", result["html"])
        self.assertIn("&lt;img src=", result["html"])
        self.assertNotIn("<script", result["html"])
        self.assertNotIn("<img ", result["html"])
        self.assertIn("raw_html_escaped", result["warnings"])
        self.assertEqual(result["plain_text"], text)

    def test_authorized_asset_reference_embeds_only_local_data(self):
        result = self.render("正文\n\n![自制示意图](asset:cover)\n\n继续正文")
        self.assertEqual(result["image_ids"], ["cover"])
        self.assertIn('src="data:image/png;base64,', result["html"])
        self.assertNotIn(str(self.root), result["html"])
        self.assertIn('alt="自制示意图"', result["html"])
        self.assertEqual(result["plain_text"], "正文\n继续正文")

    def test_repeated_image_id_only_appears_once_in_manifest_result(self):
        result = self.render("![图](asset:cover)\n\n![图](asset:cover)")
        self.assertEqual(result["image_ids"], ["cover"])
        self.assertEqual(result["html"].count("data:image/png;base64,"), 2)

    def test_external_and_arbitrary_local_media_never_read(self):
        for target in ("https://example.com/p.png", "file:///tmp/p.png", "/tmp/p.png",
                       "../cover.png", "data:image/png;base64,eA=="):
            with self.subTest(target=target), patch("pathlib.Path.read_bytes", side_effect=AssertionError("IO")):
                self.assert_code("markdown_media_requires_asset", self.render, "![图](" + target + ")")

    def test_invalid_and_unknown_asset_ids_fail(self):
        self.assert_code("markdown_invalid_asset_reference", self.render, "![图](asset:../cover)")
        self.assert_code("markdown_asset_not_authorized", self.render, "![图](asset:unknown)")

    def test_manifest_must_be_absolute_before_any_file_is_opened(self):
        assets = copy.deepcopy(self.assets)
        assets[0]["path"] = "cover.png"
        with patch("pathlib.Path.read_bytes", side_effect=AssertionError("IO")):
            self.assert_code("absolute_asset_path_required", markdown_to_html, "正文", assets=assets)

    def test_manifest_authorization_is_rechecked(self):
        assets = copy.deepcopy(self.assets)
        assets[0]["scope"] = "x"
        self.assert_code("wechat_image_authorization_required", markdown_to_html,
                         "![图](asset:cover)", assets=assets)
        assets = copy.deepcopy(self.assets)
        assets[0]["license"] = "unknown"
        self.assert_code("image_license_unconfirmed", markdown_to_html, "正文", assets=assets)

    def test_manifest_content_digest_is_rechecked(self):
        (self.root / "cover.png").write_bytes(b"unreviewed replacement")
        self.assert_code("asset_digest_mismatch", self.render, "![图](asset:cover)")

    def test_symlink_asset_is_rejected(self):
        link = self.root / "linked.png"
        link.symlink_to(self.root / "cover.png")
        assets = copy.deepcopy(self.assets)
        assets[0]["path"] = str(link)
        self.assert_code("symlink_path", markdown_to_html, "![图](asset:cover)", assets=assets)

    def test_plain_text_parser_has_no_file_or_network_io(self):
        text = "[来源](https://docs.ollama.com/)\n\n![图](asset:cover)\n\n`**code**`"
        with patch("pathlib.Path.read_bytes", side_effect=AssertionError("file IO")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("network IO")):
            self.assertEqual(markdown_plain_text(text), "来源\n**code**")

    def test_table_converts_to_labeled_cards_with_literal_code_and_pipe(self):
        text = ("| 项目 | 说明 |\n| --- | --- |\n"
                "| 格式 | `a|b` |\n| 文本 | 转义\\|分隔与**重点** |")
        result = self.render(text)
        self.assertNotIn("<table", result["html"])
        self.assertIn("<strong>项目：</strong>格式", result["html"])
        self.assertIn("a|b", result["html"])
        self.assertIn("转义|分隔与<strong>重点</strong>", result["html"])
        self.assertEqual(result["plain_text"], "项目：格式\n说明：a|b\n项目：文本\n说明：转义|分隔与重点")
        self.assertEqual(result["plain_text"], markdown_plain_text(text))
        self.assertIn("tables_rendered_as_cards", result["warnings"])
        plain_rows = self.render(text, tables_as_cards=False)
        self.assertEqual(plain_rows["plain_text"], result["plain_text"])
        self.assertIn("tables_rendered_as_labeled_rows", plain_rows["warnings"])

    def test_table_contents_are_not_raw_html(self):
        result = self.render("| <img> | 值 |\n| --- | --- |\n| <script>x</script> | **安全** |")
        self.assertNotIn("<script", result["html"])
        self.assertNotIn("<img", result["html"])
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", result["html"])

    def test_placeholders_stop_both_text_projection_and_render(self):
        for text in ("[📝 这里写正文]", "[💬观点]", "[🖼️封面]", "[📊数据]", "TODO: 完善", "证据待补充"):
            with self.subTest(text=text):
                self.assert_code("markdown_incomplete_content", markdown_plain_text, text)
                self.assert_code("markdown_incomplete_content", self.render, text)

    def test_malformed_syntax_stops_without_silent_content_loss(self):
        for text, code in (("```python\n**still code**", "markdown_unclosed_code"),
                           ("正文 `unclosed", "markdown_unclosed_code"),
                           ("[来源](https://example.com/", "markdown_invalid_link"),
                           ("![未完成]", "markdown_invalid_asset_reference"),
                           ("[来源][id]", "markdown_reference_links_unsupported"),
                           ("[id]: javascript:evil", "markdown_reference_links_unsupported"),
                           ("| A | B |\n| --- | --- |\n| only |", "markdown_invalid_table")):
            with self.subTest(text=text):
                self.assert_code(code, self.render, text)

    def test_bounds_and_option_types_are_explicit(self):
        self.assert_code("markdown_text_required", markdown_plain_text, None)
        self.assert_code("markdown_text_required", markdown_plain_text, " ")
        self.assert_code("markdown_too_large", markdown_plain_text, "中" * 34_000)
        self.assert_code("markdown_invalid_text", markdown_plain_text, "正文\x00")
        self.assert_code("markdown_invalid_options", self.render, "正文", tables_as_cards="yes")

    def test_import_does_not_mutate_assets_or_leak_state_between_documents(self):
        original = copy.deepcopy(self.assets)
        first = self.render("[来源](https://docs.ollama.com/)\n\n![图](asset:cover)")
        second = self.render("下一篇正文")
        self.assertEqual(self.assets, original)
        self.assertEqual(first["image_ids"], ["cover"])
        self.assertEqual(second["image_ids"], [])
        self.assertEqual(second["links"], [])
        self.assertEqual(second["warnings"], [])

    def test_second_asset_read_must_still_match_reviewed_digest(self):
        actual = Path.read_bytes
        reads = []

        def replaced(path):
            data = actual(path)
            reads.append(path)
            return data if len(reads) == 1 else data + b"changed"

        with patch("pathlib.Path.read_bytes", replaced):
            self.assert_code("asset_digest_mismatch", self.render, "![图](asset:cover)")
        self.assertEqual(len(reads), 2)
        self.assertEqual(hashlib.sha256(actual(self.root / "cover.png")).hexdigest(), self.assets[0]["sha256"])


if __name__ == "__main__":
    unittest.main()
