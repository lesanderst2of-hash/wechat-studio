"""Offline layout/security tests; no remote image, model or WeChat request is made."""

import copy
import json
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from wechat_studio.rendering import render_article, sanitize_html
from wechat_studio.safety import WorkflowError

from tests.helpers import fixture


class Images(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.sources.append(dict(attrs).get("src"))


class RenderingTests(unittest.TestCase):
    def test_preview_category_matches_article_and_remains_a_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            article = fixture(tmp)
            assets = [{**article["assets"][0], "path": str(Path(tmp) / "cover.png")}]
            for category, label in (("ai_tools", "AI 工具实践"),
                                    ("product_updates", "产品更新解读"),
                                    ("project_intro", "项目介绍")):
                with self.subTest(category=category):
                    article["category"] = category
                    paths = render_article(article, assets, Path(tmp) / category)
                    for path in paths.values():
                        document = Path(path).read_text()
                        self.assertIn(label + " · 离线候选稿 · 待人工审核", document)
                        self.assertNotIn("已人工审核", document)

    def test_mobile_preview_has_every_field_and_no_network_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            article = fixture(root)
            assets = copy.deepcopy(article["assets"])
            assets[0]["path"] = str(root / assets[0]["path"])
            result = render_article(article, assets, root / "preview")
            self.assertEqual(set(result), {"body_html", "preview_html"})
            for name, path in result.items():
                self.assertTrue(Path(path).is_absolute())
                document = Path(path).read_text()
                for text in (article["title"], article["abstract"], article["author"],
                             "来源与说明", "核对时间", "AI 辅助", "待人工", "self_created"):
                    self.assertIn(text, document)
                parser = Images()
                parser.feed(document)
                self.assertEqual(len(parser.sources), 1)
                self.assertTrue(all(s.startswith("data:image/png;base64,") for s in parser.sources))
                self.assertNotIn("<script", document)
                if name == "preview_html":
                    self.assertIn("max-width:390px", document)
                    self.assertIn("Content-Security-Policy", document)
                    self.assertIn("未上传草稿", document)

    def test_article_text_is_escaped_in_every_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            article = fixture(tmp)
            article["title"] = '<img src=x onerror="alert(1)">'
            article["sections"][0]["paragraphs"] = ['<script>alert(2)</script> & 正文']
            article["sources"][0]["url"] = "javascript:alert(3)"
            assets = [{**article["assets"][0], "path": str(Path(tmp) / "cover.png")}]
            result = render_article(article, assets, Path(tmp) / "out")
            for path in result.values():
                text = Path(path).read_text()
                self.assertIn("&lt;script&gt;alert(2)&lt;/script&gt;", text)
                self.assertNotIn("<script>", text)
                self.assertNotIn('href="javascript:', text)
                self.assertIn("&lt;img", text)

    def test_sanitizer_drops_active_elements_events_and_srcset(self):
        safe = "data:image/png;base64,fixture"
        dirty = ('<p onclick="run()" style="color:#123;background-image:url(https://evil);'
                 'width:expression(alert(1));font-size:16px">正文</p>'
                 '<script>run()</script><iframe src="https://evil">secret</iframe>'
                 '<svg><script>svgRun()</script><foreignObject>hidden</foreignObject></svg>'
                 '<img src="' + safe + '" srcset="https://evil 2x" onerror="run()">'
                 '<img src="https://evil/image.png"><img src="data:image/svg+xml,evil">'
                 '<a href="javascript:run()">不安全链接</a>')
        clean = sanitize_html(dirty, allowed_image_sources=[safe])
        for rejected in ("onclick", "onerror", "srcset", "<script", "<iframe", "<svg",
                         "secret", "hidden", "svgRun", "https://evil", "expression", "javascript:"):
            self.assertNotIn(rejected, clean)
        self.assertIn("color:#123;font-size:16px", clean)
        parser = Images()
        parser.feed(clean)
        self.assertEqual(parser.sources, [safe])

    def test_sanitizer_removes_css_escapes_protocol_controls_and_html_comments(self):
        dirty = ('<!-- secret --><p style="color:red;position:fixed;'
                 'background-color:expres\\73ion(alert(1))">正文</p>'
                 '<a href="java&#10;script:alert(1)">链接</a>'
                 '<a href="https://docs.ollama.com/capabilities/structured-outputs">来源</a>')
        clean = sanitize_html(dirty)
        self.assertNotIn("secret", clean)
        self.assertNotIn("fixed", clean)
        self.assertNotIn("expres", clean)
        self.assertNotIn("script:", clean)
        self.assertIn('href="https://docs.ollama.com/', clean)
        self.assertIn('rel="noopener noreferrer"', clean)

    def test_renderer_requires_wechat_rights_digest_and_raster_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            article = fixture(tmp)
            asset = {**article["assets"][0], "path": str(Path(tmp) / "cover.png")}
            for change, error in (({"scope": "x"}, "wechat_image_authorization_required"),
                                  ({"license_basis": ""}, "wechat_image_authorization_required"),
                                  ({"sha256": "0" * 64}, "asset_digest_mismatch")):
                with self.subTest(change=change), self.assertRaisesRegex(WorkflowError, error):
                    render_article(article, [{**asset, **change}], Path(tmp) / "out")
            import hashlib
            Path(asset["path"]).write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
            asset["sha256"] = hashlib.sha256(Path(asset["path"]).read_bytes()).hexdigest()
            with self.assertRaisesRegex(WorkflowError, "unsupported_image"):
                render_article(article, [asset], Path(tmp) / "out")

    def test_checked_in_example_contains_real_sources_and_self_created_assets(self):
        root = Path(__file__).resolve().parents[1] / "examples" / "wechat"
        article = json.loads((root / "article.json").read_text())
        self.assertFalse(article["originality_declaration"])
        self.assertEqual({s["origin_id"] for s in article["sources"]}, {"ollama"})
        for claim in article["claims"]:
            self.assertTrue(any(claim["evidence_quote"] in s["excerpt"]
                                for s in article["sources"] if s["id"] in claim["source_ids"]))
        assets = [{**a, "path": str(root / a["path"])} for a in article["assets"]]
        with tempfile.TemporaryDirectory() as tmp:
            result = render_article(article, assets, tmp)
            parser = Images()
            parser.feed(Path(result["preview_html"]).read_text())
            self.assertEqual(len(parser.sources), 2)


if __name__ == "__main__":
    unittest.main()
