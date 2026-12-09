"""Pure readback comparisons; no third-party uploader, browser, files or network."""

import copy
import json
import unittest

from wechat_studio.readback import compare_draft
from wechat_studio.safety import fingerprint


FIRST = "https://mmbiz.qpic.cn/mock/" + "a" * 32 + "/0"
SECOND = "https://mmbiz.qpic.cn/mock/" + "b" * 32 + "/0"


def article(content=None):
    return {"title": "具体标题", "digest": "摘要", "author": "作者", "thumb_media_id": "cover",
            "content_source_url": "https://example.com/original?a=1&b=2", "show_cover_pic": 1,
            "need_open_comment": 0, "only_fans_can_comment": 0,
            "content": content if content is not None else (
                '<section><p>A &amp; B 事实</p><p>另一个段落。</p>'
                '<a href="https://example.com/doc?a=1&amp;b=2">来源</a>'
                '<img src="' + FIRST + '" alt="第一张"><img src="' + SECOND + '" alt="第二张"></section>')}


class ReadbackTests(unittest.TestCase):
    def test_exact_match_is_pure_and_redacted(self):
        expected = article()
        before = copy.deepcopy(expected)
        report = compare_draft(expected, expected)
        self.assertTrue(report["matched"])
        self.assertEqual(expected, before)
        self.assertEqual(report["hashes"]["expected_raw"], fingerprint(expected))
        for hidden in ("具体标题", "另一个段落", FIRST, "https://example.com"):
            self.assertNotIn(hidden, json.dumps(report, ensure_ascii=False))
        self.assertEqual(report["statistics"]["expected"]["images"], 2)

    def test_entities_whitespace_attribute_order_and_safe_style_changes_match(self):
        expected = article('<section><p style="color:#222;font-size:16px"> A &amp; B </p></section>')
        observed = article('<section>\n <p style="font-size:17px; color:#333">A &#38;   B</p>\n</section>')
        report = compare_draft(expected, observed)
        self.assertTrue(report["matched"], report)
        self.assertNotEqual(report["hashes"]["expected_raw"], report["hashes"]["observed_raw"])
        self.assertEqual(report["hashes"]["expected_normalized"], report["hashes"]["observed_normalized"])
        self.assertTrue(compare_draft(article('<p>Hello <span style="color:#222">world</span></p>'),
                                      article('<p>Hello world</p>'))["matched"])

    def test_missing_paragraph_or_changed_character_never_matches(self):
        for content in (article()["content"].replace('<p>另一个段落。</p>', ''),
                        article()["content"].replace("事实", "臆测")):
            self.assertFalse(compare_draft(article(), article(content))["matched"])
        self.assertFalse(compare_draft(article('<p>A B</p>'), article('<p>AB</p>'))["matched"])

    def test_missing_duplicate_paragraph_is_not_hidden_by_text_normalization(self):
        report = compare_draft(article('<p>相同</p><p>相同</p>'), article('<p>相同</p>'))
        self.assertFalse(report["matched"])

    def test_identity_cover_source_and_comment_fields_are_significant(self):
        for key, value in (("title", "另一标题"), ("digest", "另一摘要"), ("author", "另一作者"),
                           ("thumb_media_id", "other-cover"), ("content_source_url", "https://example.com/other"),
                           ("need_open_comment", 1)):
            with self.subTest(key=key):
                report = compare_draft(article(), {**article(), key: value})
                self.assertFalse(report["matched"])
                self.assertIn(key, [d["field"] for d in report["differences"]])

    def test_show_cover_pic_drift_is_surfaced_not_blocking(self):
        # WeChat does not preserve the sent show_cover_pic (live-verified
        # 2026-10-26); the difference must surface as drift, never a mismatch.
        # The fixture's external anchor likewise surfaces as links drift.
        report = compare_draft(article(), {**article(), "show_cover_pic": 0})
        self.assertTrue(report["matched"], report)
        self.assertEqual(report["differences"], [])
        self.assertEqual(report["drift"], [{"field": "show_cover_pic", "reason": "value_changed",
                                            "expected": 1, "observed": 0},
                                           {"field": "links", "reason": "external_anchors_unwrapped",
                                            "expected": 1, "observed": 1}])
        # Drift is still reported when another field blocks the match.
        report = compare_draft(article(), {**article(), "show_cover_pic": 0, "title": "另一标题"})
        self.assertFalse(report["matched"])
        self.assertEqual([d["field"] for d in report["drift"]], ["show_cover_pic", "links"])
        self.assertEqual([d["field"] for d in report["differences"]], ["title"])

    def test_link_target_and_anchor_text_are_both_checked(self):
        # Anchor TEXT is visible content and is always checked.
        observed = article(article()["content"].replace(">来源</a>", ">另一来源</a>"))
        self.assertFalse(compare_draft(article(), observed)["matched"])
        # WeChat-internal link targets are checked strictly.
        internal = article('<p><a href="https://mp.weixin.qq.com/s/abc">往期</a></p>')
        changed = article('<p><a href="https://mp.weixin.qq.com/s/other">往期</a></p>')
        self.assertFalse(compare_draft(internal, changed)["matched"])
        # External destinations are dropped by the platform at ingestion
        # (live-verified 2026-10-26), so they are not part of the
        # comparison — but their presence must surface as links drift.
        observed = article(article()["content"].replace("/doc?", "/other?"))
        report = compare_draft(article(), observed)
        self.assertTrue(report["matched"], report)
        self.assertIn(("links", "external_anchors_unwrapped"),
                      {(d["field"], d["reason"]) for d in report["drift"]})

    def test_image_order_and_alt_not_just_counts(self):
        for content in (article()["content"].replace(FIRST, "TEMP").replace(SECOND, FIRST).replace("TEMP", SECOND),
                        article()["content"].replace("第一张", "错误说明"),
                        article()["content"].replace(SECOND, FIRST)):
            report = compare_draft(article(), article(content))
            self.assertFalse(report["matched"])
            self.assertEqual(report["statistics"]["expected"]["images"],
                             report["statistics"]["observed"]["images"])
            self.assertIn("images", [d["field"] for d in report["differences"]])

    def test_code_whitespace_is_preserved(self):
        for first, second in (('<pre><code>  x = 1\n</code></pre>', '<pre><code>x = 1\n</code></pre>'),
                              ('<p style="white-space:pre-wrap">  x</p>', '<p style="white-space:pre-wrap"> x</p>')):
            self.assertFalse(compare_draft(article(first), article(second))["matched"])
        expected = article('<p style="white-space:pre-wrap !important;white-space:normal">  x</p>')
        self.assertFalse(compare_draft(expected, {**expected, "content": expected["content"].replace("  x", " x")})["matched"])

    def test_transparent_faint_and_same_surface_text_is_never_ignored(self):
        for style in ("color:rgba(0,0,0,0)", "color:rgb(0 0 0 / 0)",
                      "color:#0000", "color:#00000000", "color:transparent",
                      "color:rgba(0,0,0,0.001)", "color:rgba(0,0,0,0.99)",
                      "color:#fff;background-color:#fff", "color:white;background-color:white",
                      "color:#111;background-color:#111", "color:#eee;background-color:#fff",
                      "color:rgba(0,0,0,0);color:black", "color:hsl(0,0%,100%)"):
            with self.subTest(style=style):
                hidden = article('<p style="' + style + '">同一段正文</p>')
                self.assertFalse(compare_draft(article('<p>同一段正文</p>'), hidden)["matched"])
                self.assertFalse(compare_draft(hidden, hidden)["matched"])
        inherited = article('<section style="background-color:black"><span style="color:black">'
                            '继承后正文隐藏</span></section>')
        transparent_background = article('<section style="color:white"><p style="background-color:rgba(0,0,0,0)">'
                                         '透明背景不能让白字变可见</p></section>')
        for hidden in (inherited, transparent_background):
            self.assertFalse(compare_draft(hidden, hidden)["matched"])

    def test_tiny_font_or_line_height_cannot_pass_style_normalization(self):
        for style in ("font-size:0.001px", "font-size:0.001em", "font-size:.001%",
                      "font-size:1pt", "font-size:9px", "font-size:1000px",
                      "line-height:0.001", "line-height:0.001px", "line-height:1%",
                      "line-height:calc(1px)", "font-size:calc(0px)",
                      "font-size:0.001px !important;font-size:16px",
                      "line-height:.001;line-height:1.8", "margin-left:-10000px"):
            with self.subTest(style=style):
                hidden = article('<p style="' + style + '">同一段正文</p>')
                self.assertFalse(compare_draft(article('<p>同一段正文</p>'), hidden)["matched"])
                self.assertFalse(compare_draft(hidden, hidden)["matched"])

    def test_safe_color_size_and_transparent_background_inheritance_remain_supported(self):
        for first, second in (
                ('<p style="color:#222;font-size:16px;line-height:1.8">正文</p>',
                 '<p style="color:rgb(51,51,51);font-size:17px;line-height:1.95">正文</p>'),
                ('<p style="color:black;background-color:white">正文</p>',
                 '<p style="color:rgba(0,0,0,1);background-color:#ffffffff">正文</p>'),
                ('<section style="background-color:#000"><pre><code style="color:white"> x\n</code></pre></section>',
                 '<section style="background-color:black"><pre><code style="color:#fff;background-color:transparent"> x\n</code></pre></section>'),
                ('<p style="color:#222">正文</p>',
                 '<p style="color:#333;background-color:rgba(0,0,0,0)">正文</p>'),
                ('<p>正文</p>', '<p><span style="color:#222;font-size:16px">正文</span></p>')):
            with self.subTest(first=first):
                report = compare_draft(article(first), article(second))
                self.assertTrue(report["matched"], report)

    def test_other_layout_font_and_size_changes_remain_semantic(self):
        for first, second in (("width:100%", "width:1px"), ("font-family:monospace", "font-family:serif"),
                              ("margin-left:0", "margin-left:9000px"), ("display:block", "display:inline"),
                              ("white-space:normal", "white-space:nowrap"),
                              ("letter-spacing:0", "letter-spacing:1000px")):
            with self.subTest(first=first, second=second):
                expected = article('<p style="' + first + '">正文</p>')
                observed = article('<p style="' + second + '">正文</p>')
                self.assertTrue(compare_draft(expected, expected)["matched"])
                self.assertFalse(compare_draft(expected, observed)["matched"])
        self.assertFalse(compare_draft(article('<p><img width="100" src="' + FIRST + '"></p>'),
                                      article('<p><img width="1" src="' + FIRST + '"></p>'))["matched"])

    def test_scripts_external_images_dangerous_urls_and_styles_fail_closed(self):
        for content in ('<script>alert(1)</script>', '<p onclick="alert(1)">text</p>',
                        '<iframe src="https://example.com"></iframe>',
                        '<img src="https://example.com/tracker.png">',
                        '<a href="jav&#x61;script:alert(1)">bad</a>',
                        '<p style="background-color:url(https://example.com)">x</p>',
                        '<p style="display:none">hidden</p>', '<p><p>bad nesting</p>',
                        '<p style="display:none !important;display:block">hidden</p>',
                        '<p>appsecret=never-output-this</p>'):
            report = compare_draft(article(content), article(content))
            self.assertFalse(report["matched"], content)
            self.assertNotIn("never-output-this", json.dumps(report))

    def test_invalid_payloads_return_fixed_report_instead_of_exception(self):
        for payload in (None, {}, {**article(), "content": None}, {**article(), "need_open_comment": True}):
            self.assertFalse(compare_draft(payload, payload)["matched"])

    def test_mock_media_scheme_and_void_serialization_are_supported(self):
        url = "mock-media://" + "c" * 32
        self.assertTrue(compare_draft(article('<p>x<br><img src="' + url + '"></p>'),
                                      article('<p>x<br/><img alt="" src="' + url + '"/></p>'))["matched"])

    def test_wechat_live_readback_forms_match(self):
        # Live forms verified 2026-10-26: add_material hands back an
        # http://.../0 image URL; draft readback spells the same asset
        # https://.../640?wx_fmt=... under data-src, and external anchors
        # are stripped at ingestion while their text is preserved.
        token = "c" * 32
        sent = article('<section><p>正文。</p>'
                       '<img src="http://mmbiz.qpic.cn/sz_mmbiz_png/' + token + '/0" alt="配图">'
                       '<p>来源：<a href="https://example.com/paper" rel="noopener noreferrer">论文原文</a></p></section>')
        observed = article('<section><p>正文。</p>'
                           '<img data-src="https://mmbiz.qpic.cn/sz_mmbiz_png/' + token + '/640?wx_fmt=png" alt="配图">'
                           '<p>来源：论文原文</p></section>')
        report = compare_draft(sent, observed)
        self.assertTrue(report["matched"], report)
        for key in ("blocks", "images", "body_chars"):
            self.assertEqual(report["statistics"]["expected"][key],
                             report["statistics"]["observed"][key])
        self.assertEqual((report["statistics"]["expected"]["links"],
                          report["statistics"]["observed"]["links"]), (1, 0))
        drift = {(entry["field"], entry["reason"]): entry for entry in report["drift"]}
        entry = drift[("links", "external_anchors_unwrapped")]
        self.assertEqual((entry["expected"], entry["observed"]), (1, 0))

    def test_mmbiz_renditions_match_but_a_different_asset_does_not(self):
        sent = article('<p><img src="http://mmbiz.qpic.cn/sz_mmbiz_png/' + "c" * 32 + '/0"></p>')
        for spelling in ("https://mmbiz.qpic.cn/sz_mmbiz_png/" + "c" * 32 + "/640?wx_fmt=png",
                         "https://mmbiz.qpic.cn/sz_mmbiz_png/" + "c" * 32 + "/1080",
                         "http://mmbiz.qpic.cn/sz_mmbiz_png/" + "c" * 32 + "/0"):
            self.assertTrue(compare_draft(sent, article('<p><img src="' + spelling + '"></p>'))["matched"], spelling)
        other = article('<p><img src="https://mmbiz.qpic.cn/sz_mmbiz_png/' + "d" * 32 + '/640?wx_fmt=png"></p>')
        self.assertFalse(compare_draft(sent, other)["matched"])

    def test_http_non_mmbiz_and_external_images_still_fail_closed(self):
        for content in ('<p><img src="http://example.com/x.png"></p>',
                        '<p><img src="http://mmbiz.qpic.cn.evil.com/sz_mmbiz_png/' + "c" * 32 + '/0"></p>',
                        '<p><img src="https://mmbiz.qpic.cn@evil.com/sz_mmbiz_png/' + "c" * 32 + '/0"></p>',
                        '<p><img src="https://example.com/x.png"></p>'):
            report = compare_draft(article(content), article(content))
            self.assertFalse(report["matched"], content)

    def test_conflicting_src_and_data_src_fail_closed(self):
        conflict = '<p><img src="' + FIRST + '" data-src="' + SECOND + '"></p>'
        self.assertFalse(compare_draft(article(conflict), article(conflict))["matched"])
        same = '<p><img src="' + FIRST + '" data-src="' + FIRST + '"></p>'
        self.assertTrue(compare_draft(article(same), article(same))["matched"])

    def test_wechat_internal_links_stay_strict(self):
        sent = article('<p><a href="https://mp.weixin.qq.com/s/abc">往期文章</a></p>')
        self.assertFalse(compare_draft(sent, article('<p>往期文章</p>'))["matched"])
        changed = article('<p><a href="https://mp.weixin.qq.com/s/other">往期文章</a></p>')
        self.assertFalse(compare_draft(sent, changed)["matched"])


if __name__ == "__main__":
    unittest.main()
