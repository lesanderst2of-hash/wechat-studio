"""Repository articles upload only to the draft box and never delete themselves."""

import io
import json
import struct
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_studio.article_files import (_plain, image_limit_problem, parse_article,
                                         parse_front_matter, render_html)
from wechat_studio.article_sync import sync_articles
from wechat_studio.cli import main
from wechat_studio.safety import WorkflowError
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

    def test_plain_digest_keeps_leading_numbers_and_strips_real_markers(self):
        self.assertEqual(_plain("2026年新款发布，值得一看。"), "2026年新款发布，值得一看。")
        self.assertEqual(_plain("3.5倍性能提升。"), "3.5倍性能提升。")
        self.assertEqual(_plain("# 标题\n\n1. 第一项\n- 列表\n> 引用"), "标题 第一项 列表 引用")
        with TemporaryDirectory() as temp:
            folder = write_article(Path(temp), abstract="",
                                   body="2026年最值得关注的三个变化，逐个说清。\n")
            article = parse_article(folder)
            self.assertTrue(article["digest"].startswith("2026年最值得关注"))

    def test_unclosed_bold_stays_literal_instead_of_an_empty_em(self):
        with TemporaryDirectory() as temp:
            folder = write_article(Path(temp), body="价格 **未闭合的强调。\n\n正常 **加粗** 收尾。\n")
            html = render_html(parse_article(folder), lambda ref: ref)
            self.assertIn("**未闭合的强调", html)
            self.assertIn("<strong", html)
            self.assertNotIn("<em", html)

    def test_front_matter_tolerates_bom_crlf_and_fence_whitespace(self):
        # Files saved by Windows editors: UTF-8 BOM, CRLF endings, trailing
        # spaces on the fences, and a closing fence at EOF with no body yet.
        meta, body = parse_front_matter(
            "\ufeff--- \r\ntitle: 标题\r\nauthor: 作者\r\n---\t\r\n正文。\r\n")
        self.assertEqual(meta, {"title": "标题", "author": "作者"})
        self.assertEqual(body, "正文。\r\n")
        meta, body = parse_front_matter("---\ntitle: 标题\nauthor: 作者\n---")
        self.assertEqual(meta["title"], "标题")
        self.assertEqual(body, "")
        for bad in ("title: 标题\n---\n正文", "---\ntitle: 标题\n正文",
                    "----\ntitle: 标题\n---\n正文", None):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(WorkflowError, "^article_front_matter_invalid$"):
                    parse_front_matter(bad)
        with TemporaryDirectory() as temp:
            folder = write_article(Path(temp))
            source = folder / "index.md"
            source.write_bytes(b"\xef\xbb\xbf" + source.read_bytes())
            self.assertEqual(parse_article(folder)["title"], "插图、图注和并排")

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

    def test_content_changed_without_record_never_creates_a_second_draft(self):
        folder = write_article(self.articles)
        first = self.sync()
        self.assertEqual(first["articles"][0]["status"], "uploaded")
        uploaded_hash = first["articles"][0]["content_hash"]
        self.record.unlink()
        (folder / "index.md").write_text(
            (folder / "index.md").read_text(encoding="utf-8") + "\n多写一句。\n", encoding="utf-8")
        for _ in range(2):
            changed = self.sync()
            self.assertEqual(changed["articles"][0]["status"], "skipped")
            self.assertEqual(changed["articles"][0]["reason"], "content_changed")
            self.assertEqual(
                [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 1)
            self.assertEqual(
                [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/update"), 0)
        row = self.store.db.execute(
            "SELECT content_hash, state FROM wc_article_files").fetchone()
        self.assertEqual(row["state"], "verified")
        self.assertEqual(row["content_hash"], uploaded_hash)
        updated = self.sync(update=True)
        self.assertEqual(updated["articles"][0]["status"], "uploaded")
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 1)
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/update"), 1)

    def test_failed_update_without_record_keeps_the_verified_link(self):
        folder = write_article(self.articles)
        self.assertEqual(self.sync()["articles"][0]["status"], "uploaded")
        self.record.unlink()
        (folder / "index.md").write_text(
            (folder / "index.md").read_text(encoding="utf-8") + "\n多写一句。\n", encoding="utf-8")
        original = self.transport.request
        attempts = {"n": 0}

        def request(method, path, **kwargs):
            if path == "/cgi-bin/draft/update":
                attempts["n"] += 1
                return {"errcode": 45009, "errmsg": "simulated update failure"}
            return original(method, path, **kwargs)

        self.transport.request = request
        failed = self.sync(update=True)
        self.assertEqual(failed["articles"][0]["status"], "error")
        self.assertTrue(failed["articles"][0]["verified"])
        self.assertEqual(attempts["n"], 1)
        self.transport.request = original
        changed = self.sync()
        self.assertEqual(changed["articles"][0]["reason"], "content_changed")
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 1)
        updated = self.sync(update=True)
        self.assertEqual(updated["articles"][0]["status"], "uploaded")
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 1)
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/update"), 1)

    def test_preview_failure_is_per_article_and_the_batch_continues(self):
        write_article(self.articles, slug="a-one")
        write_article(self.articles, slug="b-two")
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        refused = sync_articles(self.articles, store=self.store, adapter=self.adapter,
                                record_file=self.record, preview_dir=blocker)
        self.assertEqual([item["status"] for item in refused["articles"]], ["error", "error"])
        self.assertEqual([item["error"] for item in refused["articles"]],
                         ["article_preview_unwritable", "article_preview_unwritable"])
        self.assertFalse(self.record.exists())
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 0)
        recovered = self.sync()
        self.assertEqual([item["status"] for item in recovered["articles"]],
                         ["uploaded", "uploaded"])

    def test_record_loss_backfills_and_unverified_recovers_without_a_new_draft(self):
        write_article(self.articles)
        first = self.sync()
        media_id = first["articles"][0]["media_id"]
        self.record.unlink()
        backfilled = self.sync()
        self.assertEqual(backfilled["articles"][0]["status"], "skipped")
        self.assertEqual(backfilled["articles"][0]["reason"], "unchanged")
        self.assertEqual(backfilled["articles"][0]["media_id"], media_id)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(record["articles"][0]["media_id"], media_id)
        self.record.unlink()
        with self.store.transaction() as db:
            db.execute("UPDATE wc_article_files SET state='unverified'")
        gets = [call["path"] for call in self.transport.calls].count(_GET)
        recovered = self.sync()
        self.assertEqual(recovered["articles"][0]["status"], "uploaded")
        self.assertEqual(recovered["articles"][0]["media_id"], media_id)
        self.assertIn("没有新建草稿", recovered["articles"][0]["message"])
        self.assertEqual(
            [call["path"] for call in self.transport.calls].count("/cgi-bin/draft/add"), 1)
        self.assertGreater([call["path"] for call in self.transport.calls].count(_GET), gets)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(record["articles"][0]["media_id"], media_id)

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

    def test_article_preview_and_allow_live_without_live_are_refused(self):
        # --preview-only used to bypass the live gates entirely, so
        # --preview-only --live --allow-live silently previewed instead of
        # uploading, and --allow-live alone silently fell back to the mock
        # adapter. daily-drafts already refuses the allow-without-live
        # combination; the article commands now refuse both before the
        # store (and any preview/record output) is created.
        cases = [
            (["sync-articles", "--preview-only", "--live", "--allow-live"],
             "preview_only_conflicts_with_live_upload"),
            (["sync-articles", "--preview-only", "--allow-live"],
             "preview_only_conflicts_with_live_upload"),
            (["upload-article", "--input", "a.md", "--preview-only", "--live"],
             "preview_only_conflicts_with_live_upload"),
            (["sync-articles", "--allow-live"],
             "draft_upload_live_not_authorized"),
            (["upload-article", "--input", "a.md", "--allow-live"],
             "draft_upload_live_not_authorized"),
        ]
        for index, (argv, error) in enumerate(cases):
            with self.subTest(argv=argv):
                state_dir = self.root / f"refuse-{index}"
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--state", str(state_dir / "wechat.sqlite3")] + argv)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out.getvalue()), {"error": error})
                self.assertFalse(state_dir.exists())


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
