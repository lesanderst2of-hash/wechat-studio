"""Markdown articles on disk, rendered to inline-styled WeChat HTML.

The body image limit follows the official uploadimg contract: jpg/png and
strictly below 1 MB. Permanent material images are 10 MB, but WeChat filters
image URLs in article HTML unless they came from uploadimg. This module does
not compress or rewrite image bytes.
"""

import hashlib
import re
from pathlib import Path

from .safety import WorkflowError, reject_symlink_path

UPLOADIMG_LIMIT = 1_000_000
PERMANENT_IMAGE_LIMIT = 10_000_000
VIDEO_LIMIT = 10_000_000
THEMES = ("default", "ink")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v")
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")


def _styles(theme):
    if theme == "ink":
        color = "color:#1c1a17;font-family:Georgia,serif;"
        strong = "color:#6b3a2a;font-weight:700;"
        quote_border, quote_bg = "#6b3a2a", "#f4f1ea"
        em = "font-style:italic;color:#5c574e;"
    else:
        color = "color:#222222;"
        strong = "color:#b23c32;font-weight:700;"
        quote_border, quote_bg = "#b23c32", "#faf6f3"
        em = "font-style:italic;color:#666666;"
    body = "font-size:16px;line-height:1.75;" + color
    return {
        "section": "padding:0 16px;",
        "p": "margin:0 0 16px;" + body,
        "h2": "margin:28px 0 12px;font-size:18px;line-height:1.45;font-weight:700;" + color,
        "h3": "margin:22px 0 10px;font-size:16px;line-height:1.45;font-weight:700;" + color,
        "quote": ("margin:0 0 16px;padding:8px 14px;border-left:3px solid "
                  + quote_border + ";background-color:" + quote_bg + ";"),
        "qp": "margin:0;" + body,
        "ul": "margin:0 0 16px;padding:0 0 0 22px;",
        "li": "margin:0 0 6px;" + body,
        "strong": strong,
        "em": em,
        "img": "width:100%;border-radius:8px;display:block;",
        "caption": "margin:6px 0 0;font-size:13px;line-height:1.6;color:#666666;text-align:center;",
        "imgbox": "margin:8px 0 18px;text-align:center;",
        "row": "margin:8px 0 18px;text-align:center;",
        "col": "display:inline-block;width:48%;vertical-align:top;margin:0 1% 8px;",
    }


def _esc(value):
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def parse_front_matter(text):
    if not isinstance(text, str):
        raise WorkflowError("article_front_matter_invalid")
    # Windows editors commonly save a UTF-8 BOM, CRLF endings, and trailing
    # spaces on the fence lines; none of those change the article's meaning.
    if text.startswith("\ufeff"):
        text = text[1:]
    opening = re.match(r"---[ \t]*\r?\n", text)
    if opening is None:
        raise WorkflowError("article_front_matter_invalid")
    rest = text[opening.end():]
    closing = re.search(r"(?m)^---[ \t]*(?:\r?\n|$)", rest)
    if closing is None:
        raise WorkflowError("article_front_matter_invalid")
    meta = {}
    for line in rest[:closing.start()].splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip() or key.strip() in meta:
            raise WorkflowError("article_front_matter_invalid")
        meta[key.strip()] = value.strip()
    return meta, rest[closing.end():]


def _inside(folder, ref):
    if not isinstance(ref, str) or not ref.strip() or ref.startswith(("/", "\\")):
        raise WorkflowError("article_asset_escapes_folder")
    parts = Path(ref).parts
    if ".." in parts or any(part.startswith("/") for part in parts):
        raise WorkflowError("article_asset_escapes_folder")
    path = reject_symlink_path(folder / ref)
    if path.is_symlink() or not path.is_file():
        raise WorkflowError("article_asset_missing")
    try:
        path.resolve().relative_to(folder.resolve())
    except ValueError:
        raise WorkflowError("article_asset_escapes_folder") from None
    return path


def _classify(ref):
    suffix = Path(ref).suffix.lower()
    if suffix in _VIDEO_SUFFIXES:
        return "video"
    return "image"


def article_key(folder):
    folder = folder.resolve()
    return folder.parent.name + "/" + folder.name


def content_hash(folder, text, assets):
    digest = hashlib.sha256()
    digest.update(b"index.md\0")
    digest.update(text.encode("utf-8"))
    for path in sorted(assets, key=lambda item: item.resolve().relative_to(folder.resolve()).as_posix()):
        relative = path.resolve().relative_to(folder.resolve()).as_posix()
        digest.update(b"\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def parse_article(folder):
    folder = reject_symlink_path(folder)
    if folder.is_symlink() or not folder.is_dir():
        raise WorkflowError("article_folder_invalid")
    source = reject_symlink_path(folder / "index.md")
    if source.is_symlink() or not source.is_file():
        raise WorkflowError("article_index_missing")
    try:
        text = source.read_text(encoding="utf-8")
    except UnicodeError:
        raise WorkflowError("article_utf8_required") from None
    meta, body = parse_front_matter(text)
    title = meta.get("title", "").strip()
    author = meta.get("author", "").strip()
    abstract = meta.get("abstract", "").strip()
    if not title:
        raise WorkflowError("article_title_required")
    if len(title) > 32:
        raise WorkflowError("article_title_too_long")
    if not author:
        raise WorkflowError("article_author_required")
    if len(author) > 16:
        raise WorkflowError("article_author_too_long")
    if len(abstract) > 120:
        raise WorkflowError("article_abstract_too_long")
    theme = meta.get("theme", "default").strip() or "default"
    if theme not in THEMES:
        raise WorkflowError("article_theme_unknown")
    images, videos = [], []
    for alt, ref in _IMAGE.findall(body):
        if ref.startswith(("http://", "https://", "data:")):
            raise WorkflowError("external_image_not_allowed")
        path = _inside(folder, ref)
        item = {"alt": alt.strip(), "ref": ref, "path": path}
        if _classify(ref) == "video":
            videos.append(item)
        else:
            images.append(item)
    cover = None
    if meta.get("cover"):
        cover = _inside(folder, meta["cover"])
    assets = [item["path"] for item in images + videos]
    if cover is not None:
        assets.append(cover)
    digest = abstract or _plain(body)[:120]
    if not digest.strip():
        raise WorkflowError("article_digest_required")
    return {
        "folder": folder,
        "slug": folder.name,
        "path": article_key(folder),
        "title": title,
        "author": author,
        "abstract": abstract,
        "digest": digest[:120],
        "direction": meta.get("direction", "").strip(),
        "theme": theme,
        "cover": cover,
        "body": body,
        "text": text,
        "images": images,
        "videos": videos,
        "content_hash": content_hash(folder, text, assets),
    }


def image_limit_problem(path):
    """Return an error code when a body image cannot be sent to uploadimg.

    Official uploadimg (the only URL WeChat keeps inside article HTML) accepts
    jpg/png strictly below 1 MB. The 10 MB figure is the permanent-material
    image cap and does not apply to body images.
    """
    size = path.stat().st_size
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png"} and size >= UPLOADIMG_LIMIT:
        if size > PERMANENT_IMAGE_LIMIT:
            return "image_exceeds_official_limit"
        return "image_exceeds_uploadimg_limit"
    if suffix not in {".jpg", ".jpeg", ".png"}:
        return "unsupported_body_image"
    return None


def limit_detail(path, code):
    size = path.stat().st_size
    name = path.name
    if code == "image_exceeds_official_limit":
        return (f"{name} 为 {size} 字节，超过永久素材图片 10MB（{PERMANENT_IMAGE_LIMIT} 字节）"
                f"以及正文 uploadimg 的 1MB 上限。原图未压缩，也未上传。")
    if code == "image_exceeds_uploadimg_limit":
        return (f"{name} 为 {size} 字节。正文图片必须使用 uploadimg，官方限制为 jpg/png "
                f"且小于 1MB（{UPLOADIMG_LIMIT} 字节）。永久图片素材上限是 10MB，"
                f"但图文正文不能使用那个接口返回的地址。原图未压缩，也未上传。")
    return f"{name} 不是 uploadimg 接受的 jpg/png。原图未转换，也未上传。"


def _plain(body):
    text = _IMAGE.sub("", body)
    # Strip only real line markers; a bare leading number is body text
    # (e.g. "2026年…"), and an ordered-list marker needs its dot and space.
    text = re.sub(r"^[ \t]*(?:#{1,6}[ \t]*|>[ \t]?|[-*][ \t]+|\d+\.[ \t]+)", "", text, flags=re.M)
    text = text.replace("**", "").replace("*", "").replace("`", "")
    return re.sub(r"\s+", " ", text).strip()


def _render_text(text, style):
    parts, index = [], 0
    while index < len(text):
        if text.startswith("**", index):
            end = text.find("**", index + 2)
            if end != -1:
                parts.append(f'<strong style="{style["strong"]}">{_esc(text[index + 2:end])}</strong>')
                index = end + 2
                continue
            # Unclosed bold stays literal; falling through to the italic
            # branch would match the second star and emit an empty <em>.
            parts.append("**")
            index += 2
            continue
        if text.startswith("*", index):
            end = text.find("*", index + 1)
            if end != -1 and "\n" not in text[index + 1:end]:
                parts.append(f'<em style="{style["em"]}">{_esc(text[index + 1:end])}</em>')
                index = end + 1
                continue
        link = re.match(r"\[([^\]]+)\]\((https://[^)\s]+)\)", text[index:])
        if link:
            parts.append(f'<a href="{_esc(link.group(2))}">{_esc(link.group(1))}</a>')
            index += link.end()
            continue
        nxt = len(text)
        for mark in ("**", "*", "["):
            found = text.find(mark, index)
            if found != -1:
                nxt = min(nxt, found)
        if nxt == index:
            parts.append(_esc(text[index]))
            index += 1
        else:
            parts.append(_esc(text[index:nxt]))
            index = nxt
    return "".join(parts)


def _pieces(text):
    found, pos = [], 0
    for match in _IMAGE.finditer(text):
        found.append(("text", text[pos:match.start()]))
        found.append(("media", match.group(1).strip(), match.group(2)))
        pos = match.end()
    found.append(("text", text[pos:]))
    return found


def _italic_caption(block):
    stripped = block.strip()
    if (stripped.startswith("*") and stripped.endswith("*") and not stripped.startswith("**")
            and stripped.count("*") == 2 and "\n" not in stripped):
        return stripped[1:-1].strip()
    return None


def _image_html(src, alt, caption, style, *, column):
    img = f'<img src="{_esc(src)}" style="{style["img"]}"'
    if alt:
        img += f' alt="{_esc(alt)}"'
    img += ">"
    cap = caption or alt
    caption_html = f'<p style="{style["caption"]}">{_esc(cap)}</p>' if cap else ""
    if column:
        return (f'<section style="{style["col"]}">{img}{caption_html}</section>')
    return f'<section style="{style["imgbox"]}">{img}{caption_html}</section>'


def render_html(article, url_for, *, preview_notes=()):
    style = _styles(article["theme"])
    blocks = re.split(r"\n\s*\n", article["body"].strip())
    html, index = [], 0
    usable = [block for block in blocks if block.strip()]
    while index < len(usable):
        block = usable[index].strip()
        caption = None
        if index + 1 < len(usable):
            caption = _italic_caption(usable[index + 1])
        lines = block.splitlines()
        if block.startswith("```"):
            code = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
            html.append(f'<pre style="{style["p"]}"><code>{_esc(code)}</code></pre>')
        elif all(line.startswith("#") for line in lines):
            for line in lines:
                level = len(line) - len(line.lstrip("#"))
                tag = "h3" if level >= 3 else "h2"
                html.append(f'<{tag} style="{style[tag]}">{_render_text(line[level:].strip(), style)}</{tag}>')
        elif all(line.startswith(">") for line in lines):
            quote = " ".join(line[1:].strip() for line in lines)
            html.append(f'<blockquote style="{style["quote"]}"><p style="{style["qp"]}">'
                        f'{_render_text(quote, style)}</p></blockquote>')
        elif all(re.match(r"[-] ", line) for line in lines):
            items = "".join(f'<li style="{style["li"]}">{_render_text(line[2:].strip(), style)}</li>'
                            for line in lines)
            html.append(f'<ul style="{style["ul"]}">{items}</ul>')
        elif all(re.match(r"\d+\. ", line) for line in lines):
            ordered = []
            for line in lines:
                text = re.sub(r"^\d+\. ", "", line).strip()
                ordered.append(f'<li style="{style["li"]}">{_render_text(text, style)}</li>')
            items = "".join(ordered)
            html.append(f'<ol style="{style["ul"]}">{items}</ol>')
        else:
            pieces = _pieces(block)
            media = [item for item in pieces if item[0] == "media" and _classify(item[2]) == "image"]
            texts = [item[1] for item in pieces if item[0] == "text"]
            image_only = bool(media) and all(not part.strip() for part in texts)
            if image_only:
                if caption is None:
                    caption_for = None
                else:
                    index += 1
                    caption_for = caption
                if len(media) >= 2:
                    columns = "".join(
                        _image_html(url_for(ref), alt, alt, style, column=True)
                        for _kind, alt, ref in media)
                    html.append(f'<section style="{style["row"]}">{columns}</section>')
                    if caption_for:
                        html.append(f'<p style="{style["caption"]}">{_esc(caption_for)}</p>')
                else:
                    _kind, alt, ref = media[0]
                    html.append(_image_html(url_for(ref), alt, caption_for or alt, style, column=False))
            else:
                chunks = []
                for kind, *rest in pieces:
                    if kind == "text":
                        rendered = _render_text(rest[0], style)
                        if rendered:
                            chunks.append(rendered)
                    elif _classify(rest[1]) == "image":
                        chunks.append(_image_html(url_for(rest[1]), rest[0], rest[0], style, column=False))
                if chunks:
                    html.append(f'<p style="{style["p"]}">' + "".join(chunks) + "</p>")
        index += 1
    for note in preview_notes:
        html.append(f'<p style="{style["caption"]}">{_esc(note)}</p>')
    return f'<section style="{style["section"]}">' + "".join(html) + "</section>"


def preview_document(article, fragment):
    title = _esc(article["title"])
    return ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            f"<title>{title}</title></head>"
            "<body style=\"margin:0;background-color:#f3f3f3;\">"
            "<div style=\"max-width:420px;margin:24px auto;background-color:#ffffff;padding:12px 0;\">"
            f"{fragment}</div></body></html>")


def write_preview(article, directory, url_for, notes=()):
    directory.mkdir(parents=True, exist_ok=True)
    fragment = render_html(article, url_for, preview_notes=notes)
    target = directory / (article["slug"] + ".html")
    target.write_text(preview_document(article, fragment), encoding="utf-8")
    return target
