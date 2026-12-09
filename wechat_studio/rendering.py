"""Offline, inline-styled WeChat layout. Untrusted article fields remain plain text.

The data images in these files are for local preview. A future live adapter must upload
images and substitute official returned URLs before creating a real WeChat draft.
"""

import base64
import html
import os
import re
import tempfile
from html.parser import HTMLParser
from pathlib import Path

from .editorial import validate_assets
from .safety import WorkflowError, https_url, reject_symlink_path


_TAGS = frozenset("section div p h1 h2 h3 span strong em ul ol li blockquote br hr a img figure figcaption".split())
_VOID = frozenset(("br", "hr", "img"))
_BLOCKED = frozenset("script style iframe object embed svg math form input button textarea select template link meta base".split())
_CSS = frozenset("color background-color font-size font-weight font-family line-height margin margin-top margin-right margin-bottom margin-left padding padding-top padding-right padding-bottom padding-left border border-top border-bottom border-left border-radius max-width width text-align letter-spacing word-break overflow-wrap display box-sizing white-space".split())


def _escape(value):
    return html.escape(str(value), quote=True)


def _style(value):
    declarations = []
    for entry in value.split(";"):
        key, sep, val = entry.partition(":")
        key, val = key.strip().lower(), val.strip()
        # No URL, functions, escapes, strings, at-rules, or vendor properties.
        if sep and key in _CSS and re.fullmatch(r"[a-zA-Z0-9#.,% \-]+", val):
            declarations.append(key + ":" + val)
    return ";".join(declarations)


class _Cleaner(HTMLParser):
    def __init__(self, allowed_image_sources):
        super().__init__(convert_charrefs=True)
        self.images = set(allowed_image_sources)
        self.result, self.opened, self.blocked = [], [], []

    def handle_starttag(self, tag, attrs):
        if self.blocked:
            if tag in _BLOCKED and tag not in ("input", "link", "meta", "base", "embed"):
                self.blocked.append(tag)
            return
        if tag in _BLOCKED:
            if tag not in ("input", "link", "meta", "base", "embed"):
                self.blocked.append(tag)
            return
        if tag not in _TAGS:
            return
        raw = dict(attrs)
        clean = []
        if raw.get("style") and (style := _style(raw["style"])):
            clean.append(("style", style))
        if tag == "img":
            if raw.get("src") not in self.images:
                return
            clean.extend((("src", raw["src"]), ("alt", raw.get("alt", ""))))
        if tag == "a" and raw.get("href"):
            try:
                clean.append(("href", https_url(raw["href"])))
                clean.append(("rel", "noopener noreferrer"))
            except WorkflowError:
                pass
        self.result.append("<" + tag + "".join(
            " " + k + '="' + _escape(v) + '"' for k, v in clean) + ">")
        if tag not in _VOID:
            self.opened.append(tag)

    def handle_endtag(self, tag):
        if self.blocked:
            if tag == self.blocked[-1]:
                self.blocked.pop()
            return
        if tag in self.opened:
            while self.opened:
                current = self.opened.pop()
                self.result.append("</" + current + ">")
                if current == tag:
                    break

    def handle_data(self, data):
        if not self.blocked:
            self.result.append(_escape(data))

    def finish(self):
        while self.opened:
            self.result.append("</" + self.opened.pop() + ">")
        return "".join(self.result)


def sanitize_html(fragment, *, allowed_image_sources=()):
    """Small strict allowlist, without trusting imported HTML, attributes or CSS.

    Only callers' exact image sources survive. No remote image is permitted unless
    deliberately listed by the caller. Rendering itself lists only verified local data.
    """
    parser = _Cleaner(allowed_image_sources)
    parser.feed(str(fragment))
    parser.close()
    return parser.finish()


def _data_image(asset):
    path = Path(asset["path"])
    if not path.is_absolute():
        raise WorkflowError("absolute_asset_path_required")
    data = path.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif data.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        kind = "gif"
    else:
        kind = "webp"
    return "data:image/" + kind + ";base64," + base64.b64encode(data).decode("ascii")


def _write(path, value):
    if path.is_symlink():
        raise WorkflowError("symlink_output")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".preview-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def render_article(article, assets, output_dir):
    """Write sanitized body and a standalone mobile preview; never sends requests.

    ``assets`` contains absolute local paths with WeChat-specific authorization and
    matching sha256 digests. Paths returned under body_html/preview_html are absolute.
    This renderer is not a review approval or a WeChat upload acknowledgement.
    """
    validate_assets(assets)
    images = {a["id"]: _data_image(a) for a in assets}
    cover = next(a for a in assets if a["role"] == "cover")
    text_style = "margin:0 0 19px;font-size:16px;line-height:1.95;color:#263247;overflow-wrap:anywhere"
    small_style = "font-size:12px;line-height:1.8;color:#667085;overflow-wrap:anywhere"
    category = {"ai_tools": "AI 工具实践", "product_updates": "产品更新解读",
                "project_intro": "项目介绍"}.get(article.get("category"), "内容候选")

    def image(asset):
        return ('<figure style="margin:24px 0"><img src="' + images[asset["id"]]
                + '" alt="' + _escape(asset.get("alt", "自制示意图"))
                + '" style="display:block;width:100%;max-width:100%;border-radius:10px">'
                + '<figcaption style="' + small_style + '">'
                + _escape(asset.get("caption", "自制几何示意图，非产品截图"))
                + "</figcaption></figure>")

    pieces = ['<section style="font-family:system-ui;font-size:16px;color:#263247">',
              '<p style="' + small_style + '">' + category + ' · 离线候选稿 · 待人工审核</p>',
              '<h1 style="font-size:27px;line-height:1.45;margin:10px 0 14px;color:#10223a">'
              + _escape(article.get("title", "")) + "</h1>",
              '<p style="' + small_style + '">' + _escape(article.get("author", "")) + "</p>",
              '<p style="padding:16px;border-left:3px solid #187d82;background-color:#edf7f6;'
              'line-height:1.8;margin:24px 0">' + _escape(article.get("abstract", "")) + "</p>",
              image(cover)]
    inline = [a for a in assets if a["role"] == "inline"]
    markdown = article.get("body_format") == "markdown"
    referenced_images = set()
    for index, section in enumerate(article.get("sections", [])):
        if section.get("heading"):
            pieces.append('<h2 style="font-size:20px;line-height:1.6;margin:30px 0 14px;'
                          'color:#10223a">' + _escape(section["heading"]) + "</h2>")
        for para in section.get("paragraphs", []):
            if markdown:
                from .markdown_import import markdown_to_html
                fragment = markdown_to_html(para, assets=assets)
                pieces.append(fragment["html"])
                referenced_images.update(fragment["image_ids"])
            else:
                pieces.append('<p style="' + text_style + '">' + _escape(para) + "</p>")
        if not markdown and index < len(inline):
            pieces.append(image(inline[index]))
    remaining = ([a for a in inline if a["id"] not in referenced_images] if markdown
                 else inline[len(article.get("sections", [])):])
    for asset in remaining:
        pieces.append(image(asset))
    pieces.append('<section style="border-top:1px solid #dce4e9;margin-top:32px;padding-top:20px">'
                  '<h2 style="font-size:16px;margin:0 0 12px">来源与说明</h2>')
    for index, source in enumerate(article.get("sources", []), 1):
        url = source.get("url", "")
        try:
            https_url(url)
        except WorkflowError:
            url = ""
        title = _escape(source.get("title", "未命名来源"))
        label = ('<a href="' + _escape(url) + '">' + title + "</a>") if url else title
        published = source.get("published_at") or source.get("published_date") or "未标注"
        pieces.append('<p style="' + small_style + '">[' + str(index) + '] ' + label + " · "
                      + _escape(source.get("publisher", "")) + "<br>发布时间："
                      + _escape(published) + "；核对时间：" + _escape(source.get("retrieved_at", "未记录"))
                      + ("<br>" + _escape(url) if url else "") + "</p>")
    pieces.append('<p style="' + small_style + '">'
                  + ("本文为 AI 辅助整理的候选稿，尚待人工事实与表达审核。" if article.get("ai_assisted")
                     else "本文为离线候选稿，尚待人工事实与表达审核。")
                  + "平台 AI 标识须按接入时实际要求确认；未申请或冒用原创声明。"
                  "</p><p style=\"" + small_style + "\">配图授权仅限下列本地素材：</p>")
    for asset in assets:
        pieces.append('<p style="' + small_style + '">' + _escape(asset["id"]) + " · "
                      + _escape(asset.get("owner", "")) + " · "
                      + _escape(asset.get("license", "")) + "："
                      + _escape(asset.get("license_basis", "")) + "</p>")
    pieces.append("</section></section>")
    body = sanitize_html("".join(pieces), allowed_image_sources=images.values())
    preview = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
               '<meta name="viewport" content="width=device-width,initial-scale=1">'
               '<meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;; '
               'img-src data:; style-src &#39;unsafe-inline&#39;; base-uri &#39;none&#39;; '
               'form-action &#39;none&#39;">'
               '<title>' + _escape(article.get("title", "公众号本地预览")) + '</title></head>'
               '<body style="margin:0;padding:24px 12px;background-color:#e8eeef;'
               'font-family:system-ui"><main style="max-width:390px;margin:0 auto;'
               'background-color:#ffffff;border-radius:18px;padding:26px 22px;box-sizing:border-box">'
               '<p style="font-size:11px;letter-spacing:1px;color:#187d82;margin:0 0 24px">'
               'LOCAL PREVIEW · 本地生成 · 未上传草稿</p>' + body + '</main>'
               '<p style="max-width:390px;margin:20px auto;font-size:12px;line-height:1.7;'
               'color:#667085">离线手机宽度预览；图片为本地嵌入素材。微信客户端样式、AI 标识与接口权限'
               '需接入后另行验证。本页不会创建草稿、发表或群发。</p></body></html>')
    directory = reject_symlink_path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    body_path, preview_path = directory / "body.html", directory / "preview.html"
    _write(body_path, body)
    _write(preview_path, preview)
    return {"body_html": str(body_path), "preview_html": str(preview_path)}
