"""Repository articles upload only to the draft box and never delete themselves."""

import io
import json
import struct
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_studio.article_files import image_limit_problem, parse_article, render_html
from wechat_studio.article_sync import sync_articles
from wechat_studio.cli import main
from wechat_studio.store import Store
from wechat_studio.wechat_api import MockWechatHTTP, WechatAPIAdapter, _GET


def tiny_png(red, green, blue):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    raw = b"\x00" + bytes((red, green, blue))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def write_article(root, slug="2026-10-28-demo", body=None, **front):
    folder = root / slug
    folder.mkdir(parents=True)
    (folder / "wide.png").write_bytes(tiny_png(180, 90, 70))
    (folder / "left.png").write_bytes(tiny_png(40, 90, 120))
    (folder / "right.png").write_bytes(tiny_png(210, 170, 90))
    meta = {"title": "插图、图注和并排", "author": "内容工作室",
            "abstract": "一篇用来看正文、图注和并排的示例。", "theme": "default"}
    meta.update(front)
    lines = ["---"] + [f"{key}: {value}" for key, value in meta.items()] + ["---", ""]
    text = body if body is not None else (
        "这是正文第一段，用来看行距。\n\n"
        "## 小标题\n\n"
        "> 引用一行。\n\n"
        "![](wide.png)\n\n"
        "*河边的傍晚*\n\n"
        "![左岸](left.png) ![右岸](right.png)\n\n"
        "- 列表一项\n"
        "- **加粗**强调\n")
    (folder / "index.md").write_text("\n".join(lines) + text, encoding="utf-8")
    return folder


class ArticleLayoutTests(unittest.TestCase):
    def test_example_renders_caption_columns_and_inline_styles(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        article = parse_article(write_article(Path(tmp.name)))
        html = render_html(article, lambda ref: ref)
        self.assertIn("font-size:16px", html)
        self.assertIn("line-height:1.75", html)
        self.assertIn("padding:0 16px", html)
        self.assertIn("blockquote", html)
        self.assertIn("color:#b23c32", html)
        self.assertIn("border-radius:8px", html)
        self.assertIn("display:inline-block;width:48%", html)
        self.assertIn("河边的傍晚", html)
        self.assertIn("左岸", html)
        self.assertNotIn("<video", html)
        self.assertNotIn("<link", html)
        self.assertNotIn("stylesheet", html)
        ink = render_html({**article, "theme": "ink"}, lambda ref: ref)
        self.assertIn("color:#6b3a2a", ink)
        self.assertNotIn("<video", ink)

    def test_body_image_limit_follows_uploadimg_not_the_ten_megabyte_material_cap(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "big.jpg"
            with path.open("wb") as handle:
                handle.seek(1_000_000 - 1)
                handle.write(b"\0")
            self.assertEqual(image_limit_problem(path), "image_exceeds_uploadimg_limit")
            with path.open("wb") as handle:
                handle.seek(10_000_000)
                handle.write(b"\0")
            self.assertEqual(image_limit_problem(path), "image_exceeds_official_limit")
            small = Path(temp) / "ok.png"
            small.write_bytes(tiny_png(1, 2, 3))
            self.assertIsNone(image_limit_problem(small))


class ArticleSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.articles = self.root / "articles"
        self.articles.mkdir()
        self.store = Store(self.root / "state.sqlite3")
        self.transport = MockWechatHTTP(self.root / "mock.sqlite3")
        self.adapter = WechatAPIAdapter(self.root / "api.sqlite3", transport=self.transport)
        self.record = self.root / "uploaded-articles.json"
        self.preview = self.root / "previews"

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def sync(self, **kwargs):
        return sync_articles(self.articles, store=self.store, adapter=self.adapter,
                             record_file=self.record, preview_dir=self.preview, **kwargs)

    def test_upload_verifies_records_and_does_not_repeat_or_delete(self):
        folder = write_article(self.articles)
        (folder / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8)
        text = (folder / "index.md").read_text(encoding="utf-8")
        text = text.replace("![左岸](left.png)", "![左岸](left.png)\n\n视频见素材。\n\n![](clip.mp4)")
        # Keep the video reference in the markdown the parser scans.
        text = (folder / "index.md").read_text(encoding="utf-8") + "\n\n![](clip.mp4)\n"
        (folder / "index.md").write_text(text, encoding="utf-8")
        first = self.sync()
        self.assertEqual(first["publications"], 0)
        self.assertEqual(first["mass_sends"], 0)
        self.assertFalse(first["deleted"])
        self.assertFalse(first["pushed"])
        item = first["articles"][0]
        self.assertEqual(item["status"], "uploaded")
        self.assertTrue(item["verified"])
        self.assertTrue(item["media_id"])
        self.assertEqual(item["videos"][0]["media_id"][:5], "mock-")
        self.assertIsNone(item["videos"][0]["error"])
        self.assertTrue((folder / "index.md").is_file())
        self.assertTrue((folder / "wide.png").is_file())
        self.assertTrue((folder / "clip.mp4").is_file())
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(set(record["articles"][0]),
                         {"path", "content_hash", "title", "media_id", "uploaded_at", "verified"})
        self.assertTrue(record["articles"][0]["verified"])
        self.assertEqual(record["articles"][0]["path"], "articles/2026-10-28-demo")
        preview = Path(item["preview"]).read_text(encoding="utf-8")
        self.assertIn("display:inline-block;width:48%", preview)
        self.assertNotIn("<video", preview)
        adds = [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add")
        second = self.sync()
        self.assertEqual(second["articles"][0]["status"], "skipped")
        self.assertEqual(second["articles"][0]["reason"], "unchanged")
        self.assertEqual([call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), adds)
        (folder / "index.md").write_text(
            (folder / "index.md").read_text(encoding="utf-8") + "\n多写一句。\n", encoding="utf-8")
        changed = self.sync()
        self.assertEqual(changed["articles"][0]["reason"], "content_changed")
        self.assertEqual([call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), adds)
        self.assertEqual([call["path"] for call in self.transport.calls].count("/cgi-bin/draft/update"), 0)
        updated = self.sync(update=True)
        self.assertEqual(updated["articles"][0]["status"], "uploaded")
        self.assertEqual([call["path"] for call in self.transport.calls].count("/cgi-bin/draft/update"), 1)
        schema = self.store.db.execute("SELECT value FROM wc_meta WHERE key='schema'").fetchone()[0]
        self.assertEqual(schema, "1")

    def test_oversized_image_is_rejected_and_video_failure_does_not_block_the_draft(self):
        folder = write_article(self.articles, slug="too-big")
        with (folder / "wide.png").open("wb") as handle:
            handle.seek(1_000_000 - 1)
            handle.write(b"\0")
        refused = self.sync()
        self.assertEqual(refused["articles"][0]["error"], "image_exceeds_uploadimg_limit")
        self.assertIn("1MB", refused["articles"][0]["detail"])
        self.assertFalse(self.record.exists())
        self.assertEqual([call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 0)
        folder = write_article(self.articles, slug="bad-video")
        (folder / "clip.mp4").write_bytes(b"not-an-mp4")
        text = (folder / "index.md").read_text(encoding="utf-8") + "\n\n![](clip.mp4)\n"
        (folder / "index.md").write_text(text, encoding="utf-8")
        uploaded = self.sync()
        item = next(row for row in uploaded["articles"] if row["path"].endswith("bad-video"))
        self.assertEqual(item["status"], "uploaded")
        self.assertEqual(item["videos"][0]["error"], "unsupported_video")
        self.assertIsNone(item["videos"][0]["media_id"])

    def test_failed_get_draft_does_not_record_or_create_a_second_draft(self):
        write_article(self.articles, slug="unverified")
        transport = MockWechatHTTP(self.root / "mock-fail.sqlite3")
        gets = {"n": 0}
        original = transport.request

        def request(method, path, **kwargs):
            if path == _GET:
                gets["n"] += 1
                if gets["n"] > 1:
                    return {"errcode": 40007, "errmsg": "simulated missing media"}
            return original(method, path, **kwargs)

        transport.request = request
        adapter = WechatAPIAdapter(self.root / "api-fail.sqlite3", transport=transport)
        kwargs = dict(store=self.store, adapter=adapter, record_file=self.record, preview_dir=self.preview)
        first = sync_articles(self.articles, **kwargs)
        self.assertEqual(first["articles"][0]["status"], "error")
        self.assertFalse(self.record.exists())
        adds = [call["path"] for call in transport.calls].count("/cgi-bin/draft/add")
        self.assertEqual(adds, 1)
        second = sync_articles(self.articles, **kwargs)
        self.assertEqual(second["articles"][0]["status"], "error")
        self.assertEqual([call["path"] for call in transport.calls].count("/cgi-bin/draft/add"), 1)
        self.assertFalse(self.record.exists())

    def test_cli_lists_the_record_and_the_sync_module_does_not_push(self):
        source = Path("wechat_studio/article_sync.py").read_text(encoding="utf-8")
        self.assertNotIn("subprocess", source)
        self.assertNotRegex(source, r"git\s+push")
        self.assertNotRegex(source, r"git\s+commit")
        self.assertNotIn("rmtree", source)
        guide_path = Path("articles/README.md")
        if guide_path.exists():
            guide = guide_path.read_text(encoding="utf-8")
            self.assertIn("list-uploaded-articles", guide)
            self.assertIn("不重复上传", guide)
            self.assertIn("不强制使用 Git LFS", guide)
            self.assertIn("filter-repo", guide)
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--state", str(self.root / "cli.sqlite3"), "list-uploaded-articles",
                         "--json", "--record", str(self.root / "missing.json")])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["articles"], [])

    def test_article_live_gates_refuse_before_building_any_adapter(self):
        # The article commands share _article_adapter's live gates with
        # the other live commands but had no CLI-level coverage: --live
        # needs --allow-live, exactly one credential provider, and a
        # connection declaration, in that order, before any adapter or
        # journal exists. The credentials path is never read here.
        cases = [
            (["sync-articles", "--live"], "draft_upload_live_not_authorized"),
            (["upload-article", "--input", "a.md", "--live"],
             "draft_upload_live_not_authorized"),
            (["sync-articles", "--live", "--allow-live"],
             "credential_provider_selection_required"),
            (["sync-articles", "--live", "--allow-live",
              "--credentials-file", "credentials.json", "--prompt-wechat"],
             "credential_provider_selection_required"),
            (["sync-articles", "--live", "--allow-live",
              "--credentials-file", "credentials.json"],
             "wechat_connection_required"),
        ]
        for argv, error in cases:
            with self.subTest(argv=argv):
                state_dir = self.root / f"gate-{error}-{len(argv)}"
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--state", str(state_dir / "wechat.sqlite3")] + argv)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out.getvalue()), {"error": error})
                self.assertFalse((state_dir / "article-sync-api.sqlite3").exists())
                self.assertFalse((state_dir / "article-sync-mock.sqlite3").exists())


class MultipartLimitTests(unittest.TestCase):
    def test_http_layer_accepts_jpeg_and_mp4_and_still_rejects_a_one_megabyte_jpeg(self):
        from wechat_studio.adapter import InvalidPayload
        from wechat_studio.wechat_api import _multipart_named, _multipart_video
        from wechat_studio.wechat_http import _request

        jpeg = b"\xff\xd8\xff\xd9"
        body, headers = _multipart_named(jpeg, "image.jpg", "image/jpeg")
        path, data, content_type = _request(
            "POST", "/cgi-bin/media/uploadimg",
            {"access_token": "token"}, None, body, headers)
        self.assertIn("/cgi-bin/media/uploadimg", path)
        self.assertIn(b"image/jpeg", data)
        self.assertIn("multipart/form-data", content_type)
        video = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16
        body, headers = _multipart_video(video, {"title": "片", "introduction": "说明"})
        path, data, _content_type = _request(
            "POST", "/cgi-bin/material/add_material",
            {"access_token": "token", "type": "video"}, None, body, headers)
        self.assertIn("type=video", path)
        self.assertIn(b"video.mp4", data)
        huge = b"\xff\xd8\xff" + b"\x00" * 1_000_000 + b"\xff\xd9"
        body, headers = _multipart_named(huge, "image.jpg", "image/jpeg")
        # The builder itself does not cap size; the HTTP gate does.
        with self.assertRaises(InvalidPayload):
            _request("POST", "/cgi-bin/media/uploadimg",
                     {"access_token": "token"}, None, body, headers)
        self.assertEqual(len(huge) >= 1_000_000, True)


if __name__ == "__main__":
    unittest.main()
