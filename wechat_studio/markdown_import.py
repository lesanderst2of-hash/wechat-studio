# SPDX-License-Identifier: MIT
# join_lines: Copyright (c) 2026 静水流深, WorkBuddy, MIT License.
# Source: cba04015d50bf25051db771f967cfd3b20650de6,
# experts/ilang-wechat-awesome/skills/wechat-draft-push/scripts/wechat_draft.py.
# Full upstream license: resources/licenses/WorkBuddy-MIT.txt.
# Adaptations: a bounded shared parser, escaped code, labeled table cards, retained
# HTTPS citations, explicit authorized assets, no uploads or global configuration.
"""A deliberately small, offline Markdown import boundary.

Both public functions parse the same supported syntax. The text projection never
opens files; rendering only reads absolute, separately authorized PNG manifests.
Raw HTML is text, not markup. This module is not a Markdown-to-WeChat uploader.
"""

import base64
import hashlib
import html
import re
from pathlib import Path

from .safety import WorkflowError, https_url, reject_symlink_path, safe_id, screen_secrets

_MAX_BYTES = 100_000
_MAX_LINES = 3_000
_MAX_BLOCKS = 1_000
_MAX_TOKENS = 20_000
_MAX_DEPTH = 8
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_LIST = re.compile(r"^( {0,3})([-+*]|[0-9]{1,4}[.)])[ \t]+(.+)$")
_REFERENCE = re.compile(r"^\s*\[[^\]]+\]:")
_INCOMPLETE = re.compile(r"\[(?:📝|💬|🖼\ufe0f?|📊)|\bTODO\b|待补(?:充|全|写|图|资料|证据)?", re.I)
_TEXT_STYLE = "margin:0 0 19px;font-size:16px;line-height:1.95;color:#263247;overflow-wrap:anywhere"
_CODE_STYLE = ("margin:0;padding:12px;font-family:monospace;white-space:pre-wrap;"
               "font-size:14px;line-height:1.7;background-color:#f3f5f7;overflow-wrap:anywhere")


def join_lines(parts):
    """软换行拼回一段：两边都是英文、数字的补一个空格，中文直接接上。"""
    out = parts[0] if parts else ""
    for p in parts[1:]:
        if out and p and re.search(r"[A-Za-z0-9,.;:!?)\"']$", out) and re.match(r"[A-Za-z0-9(\"']", p):
            out += " " + p
        else:
            out += p
    return out


class _Context:
    def __init__(self):
        self.links = []
        self.images = []
        self.warnings = []
        self.tokens = 0
        self.blocks = 0
        self.tables = False

    def add(self, collection, value):
        target = getattr(self, collection)
        if value not in target:
            target.append(value)

    def token(self, kind, value="", target="", children=()):
        self.tokens += 1
        if self.tokens > _MAX_TOKENS:
            raise WorkflowError("markdown_too_large")
        return {"kind": kind, "value": value, "target": target, "children": children}

    def block(self, kind, **values):
        self.blocks += 1
        if self.blocks > _MAX_BLOCKS:
            raise WorkflowError("markdown_too_large")
        return {"kind": kind, **values}


def _bracket_end(text, start):
    depth, position = 1, start + 1
    while position < len(text):
        if text[position] == "\\":
            position += 2
            continue
        if text[position] == "[":
            depth += 1
            if depth > _MAX_DEPTH:
                raise WorkflowError("markdown_nesting_exceeded")
        elif text[position] == "]":
            depth -= 1
            if depth == 0:
                return position
        position += 1
    return None


def _destination(text, start):
    depth, position = 1, start + 1
    while position < len(text):
        char = text[position]
        if char == "\\":
            # Backslashes are not an accepted path or URL escape at this boundary.
            raise WorkflowError("markdown_invalid_link")
        if char == "(":
            depth += 1
            if depth > _MAX_DEPTH:
                raise WorkflowError("markdown_nesting_exceeded")
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:position], position + 1
        position += 1
    raise WorkflowError("markdown_invalid_link")


def _link_url(value):
    try:
        return https_url(value)
    except WorkflowError:
        raise WorkflowError("markdown_unsafe_link") from None


def _run_length(text, start, char):
    end = start + 1
    while end < len(text) and text[end] == char:
        end += 1
    return end - start


def _inline(text, ctx, depth=0, *, in_link=False):
    if depth > _MAX_DEPTH:
        raise WorkflowError("markdown_nesting_exceeded")
    tokens, pending, position = [], [], 0

    def flush():
        if pending:
            tokens.append(ctx.token("text", "".join(pending)))
            pending.clear()

    while position < len(text):
        char = text[position]
        if char == "\\" and position + 1 < len(text) and text[position + 1] in r"\`*_{}[]()#+-.!>|":
            pending.append(text[position + 1])
            position += 2
            continue
        if char == "`":
            flush()
            run = _run_length(text, position, "`")
            marker = "`" * run
            end = text.find(marker, position + run)
            if end < 0:
                raise WorkflowError("markdown_unclosed_code")
            tokens.append(ctx.token("code", text[position + run:end]))
            position = end + run
            continue
        if text.startswith("**", position):
            end = text.find("**", position + 2)
            if end >= 0 and end > position + 2:
                flush()
                children = _inline(text[position + 2:end], ctx, depth + 1, in_link=in_link)
                tokens.append(ctx.token("bold", children=children))
                position = end + 2
                continue
        image = text.startswith("![", position)
        if image or char == "[":
            start = position + 1 if image else position
            end = _bracket_end(text, start)
            if end is not None and end + 1 < len(text) and text[end + 1] == "(":
                if in_link:
                    raise WorkflowError("markdown_nested_link")
                flush()
                destination, after = _destination(text, end + 1)
                label = text[start + 1:end]
                if image:
                    if not destination.startswith("asset:"):
                        raise WorkflowError("markdown_media_requires_asset")
                    try:
                        asset_id = safe_id(destination[6:])
                    except WorkflowError:
                        raise WorkflowError("markdown_invalid_asset_reference") from None
                    if re.search(r"[<>\r\n]", label):
                        raise WorkflowError("markdown_invalid_image_alt")
                    ctx.add("images", asset_id)
                    tokens.append(ctx.token("image", label, asset_id))
                else:
                    url = _link_url(destination)
                    ctx.add("links", url)
                    children = _inline(label, ctx, depth + 1, in_link=True)
                    if not _inline_text(children).strip():
                        raise WorkflowError("markdown_empty_link_label")
                    tokens.append(ctx.token("link", target=url, children=children))
                position = after
                continue
            if image:
                raise WorkflowError("markdown_invalid_asset_reference")
            if end is not None and end + 1 < len(text) and text[end + 1] == "[":
                raise WorkflowError("markdown_reference_links_unsupported")
        if char == "<":
            end = text.find(">", position + 1)
            value = text[position + 1:end] if end >= 0 else ""
            if re.match(r"[A-Za-z][A-Za-z0-9+.\-]*:", value):
                if in_link:
                    raise WorkflowError("markdown_nested_link")
                flush()
                url = _link_url(value)
                ctx.add("links", url)
                tokens.append(ctx.token("link", target=url,
                                        children=(ctx.token("text", url),)))
                position = end + 1
                continue
            if re.match(r"/?[A-Za-z!][^>]*", value):
                ctx.add("warnings", "raw_html_escaped")
        pending.append(char)
        position += 1
    flush()
    return tokens


def _inline_text(tokens):
    return "".join(_inline_text(t["children"]) if t["kind"] in ("bold", "link")
                   else "" if t["kind"] == "image" else t["value"] for t in tokens)


def _table_cells(line):
    cells, pending, position, code = [], [], 0, None
    last_separator = False
    while position < len(line):
        char = line[position]
        if char == "\\" and position + 1 < len(line):
            pending.extend((char, line[position + 1]))
            position += 2
            last_separator = False
            continue
        if char == "`":
            run = _run_length(line, position, "`")
            marker = "`" * run
            if code is None:
                code = marker
            elif code == marker:
                code = None
            pending.append(marker)
            position += run
            last_separator = False
            continue
        if char == "|" and code is None:
            cells.append("".join(pending).strip())
            pending = []
            last_separator = True
        else:
            pending.append(char)
            last_separator = False
        position += 1
    cells.append("".join(pending).strip())
    if line.startswith("|"):
        cells.pop(0)
    if last_separator:
        cells.pop()
    return cells


def _table_separator(line):
    cells = _table_cells(line.strip())
    return len(cells) >= 2 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _rule(line):
    return bool(re.fullmatch(r" {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})", line))


def _special(lines, index):
    line = lines[index]
    return (not line.strip() or _FENCE.match(line) or _HEADING.match(line)
            or _LIST.match(line) or re.match(r"^ {0,3}>", line) or _rule(line)
            or _REFERENCE.match(line)
            or index + 1 < len(lines) and "|" in line and _table_separator(lines[index + 1]))


def _blocks(lines, ctx, depth=0):
    if depth > _MAX_DEPTH:
        raise WorkflowError("markdown_nesting_exceeded")
    result, index = [], 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if _REFERENCE.match(line):
            raise WorkflowError("markdown_reference_links_unsupported")
        if match := _FENCE.match(line):
            marker, language = match.groups()
            if not re.fullmatch(r"[A-Za-z0-9_+.\-]{0,40}", language.strip()):
                raise WorkflowError("markdown_invalid_code_fence")
            code, index = [], index + 1
            while index < len(lines) and not re.fullmatch(
                r" {0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}\s*", lines[index]
            ):
                code.append(lines[index])
                index += 1
            if index == len(lines):
                raise WorkflowError("markdown_unclosed_code")
            result.append(ctx.block("code", value="\n".join(code)))
            index += 1
            continue
        if match := _HEADING.match(line):
            value = re.sub(r"[ \t]+#+[ \t]*$", "", match[2])
            result.append(ctx.block("heading", level=min(3, len(match[1])),
                                    content=_inline(value, ctx)))
            index += 1
            continue
        if _rule(line):
            result.append(ctx.block("rule"))
            index += 1
            continue
        if re.match(r"^ {0,3}>", line):
            quote = []
            while index < len(lines) and re.match(r"^ {0,3}>", lines[index]):
                quote.append(re.sub(r"^ {0,3}>[ \t]?", "", lines[index]))
                index += 1
            result.append(ctx.block("quote", children=_blocks(quote, ctx, depth + 1)))
            continue
        if match := _LIST.match(line):
            ordered = match[2][0].isdigit()
            items = []
            while index < len(lines) and (match := _LIST.match(lines[index])):
                if match[2][0].isdigit() != ordered:
                    break
                if match[1]:
                    ctx.add("warnings", "indented_list_rendered_flat")
                parts, index = [match[3]], index + 1
                while index < len(lines) and lines[index].startswith("  ") and not _special(lines, index):
                    parts.append(lines[index].strip())
                    index += 1
                items.append(_inline(join_lines(parts), ctx))
            result.append(ctx.block("list", ordered=ordered, items=items))
            continue
        if index + 1 < len(lines) and "|" in line and _table_separator(lines[index + 1]):
            headers = _table_cells(line.strip())
            columns = len(_table_cells(lines[index + 1].strip()))
            if len(headers) != columns or columns > 12:
                raise WorkflowError("markdown_invalid_table")
            headers = [_inline(cell, ctx) for cell in headers]
            index += 2
            rows = []
            while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                row = _table_cells(lines[index].strip())
                if len(row) != columns or len(rows) >= 100:
                    raise WorkflowError("markdown_invalid_table")
                rows.append([_inline(cell, ctx) for cell in row])
                index += 1
            if not rows:
                raise WorkflowError("markdown_table_rows_required")
            ctx.tables = True
            result.append(ctx.block("table", headers=headers, rows=rows))
            continue
        parts, index = [line.strip()], index + 1
        while index < len(lines) and not _special(lines, index):
            parts.append(lines[index].strip())
            index += 1
        result.append(ctx.block("paragraph", content=_inline(join_lines(parts), ctx)))
    return result


def _parse(text):
    if not isinstance(text, str) or not text.strip():
        raise WorkflowError("markdown_text_required")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise WorkflowError("markdown_invalid_text") from None
    if size > _MAX_BYTES:
        raise WorkflowError("markdown_too_large")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        raise WorkflowError("markdown_invalid_text")
    if _INCOMPLETE.search(text):
        raise WorkflowError("markdown_incomplete_content")
    screen_secrets(text)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) > _MAX_LINES:
        raise WorkflowError("markdown_too_large")
    ctx = _Context()
    return _blocks(lines, ctx), ctx


def _plain(blocks):
    pieces = []
    for block in blocks:
        kind = block["kind"]
        if kind in ("paragraph", "heading"):
            value = _inline_text(block["content"])
        elif kind == "code":
            value = block["value"]
        elif kind == "list":
            value = "\n".join(_inline_text(item) for item in block["items"])
        elif kind == "quote":
            value = _plain(block["children"])
        elif kind == "table":
            value = "\n".join(
                (_inline_text(header) + "：" if _inline_text(header) else "") + _inline_text(cell)
                for row in block["rows"] for header, cell in zip(block["headers"], row))
        else:
            value = ""
        if value:
            pieces.append(value)
    return "\n".join(pieces)


def markdown_plain_text(text):
    """Return the reviewed text projection without file, network, or asset IO.

    Link labels and literal code remain; image alt text is intentionally not body
    text. Unsupported media syntax and unfinished placeholders still fail closed.
    """
    blocks, _ = _parse(text)
    return _plain(blocks)


def _render_inline(tokens, images):
    pieces = []
    for token in tokens:
        kind, value = token["kind"], token["value"]
        if kind == "bold":
            pieces.append("<strong>" + _render_inline(token["children"], images) + "</strong>")
        elif kind == "link":
            pieces.append('<a href="' + html.escape(token["target"], quote=True) + '">'
                          + _render_inline(token["children"], images) + "</a>")
        elif kind == "code":
            pieces.append('<span style="font-family:monospace;white-space:pre-wrap;background-color:#f3f5f7">'
                          + html.escape(value) + "</span>")
        elif kind == "image":
            pieces.append('<img src="' + images[token["target"]] + '" alt="'
                          + html.escape(value, quote=True)
                          + '" style="display:block;max-width:100%;margin:16px 0">')
        else:
            pieces.append(html.escape(value))
    return "".join(pieces)


def _render(blocks, images, *, tables_as_cards):
    pieces = []
    for block in blocks:
        kind = block["kind"]
        if kind == "paragraph":
            pieces.append('<p style="' + _TEXT_STYLE + '">'
                          + _render_inline(block["content"], images) + "</p>")
        elif kind == "heading":
            tag = "h" + str(block["level"])
            pieces.append("<" + tag + ' style="font-size:20px;line-height:1.6;margin:26px 0 12px">'
                          + _render_inline(block["content"], images) + "</" + tag + ">")
        elif kind == "code":
            pieces.append('<p style="' + _CODE_STYLE + '">'
                          + html.escape(block["value"]).replace("\n", "<br>") + "</p>")
        elif kind == "quote":
            pieces.append('<blockquote style="margin:18px 0;padding:12px 16px;border-left:3px solid #187d82">'
                          + _render(block["children"], images, tables_as_cards=tables_as_cards)
                          + "</blockquote>")
        elif kind == "list":
            tag = "ol" if block["ordered"] else "ul"
            pieces.append("<" + tag + ' style="padding-left:24px;line-height:1.95">')
            pieces.extend("<li>" + _render_inline(item, images) + "</li>" for item in block["items"])
            pieces.append("</" + tag + ">")
        elif kind == "table":
            style = ("margin:16px 0;padding:14px;border:1px solid #dce4e9;border-radius:8px"
                     if tables_as_cards else "margin:16px 0")
            for row in block["rows"]:
                pieces.append('<section style="' + style + '">')
                for header, cell in zip(block["headers"], row):
                    label = (_render_inline(header, images) + "：") if _inline_text(header) else ""
                    pieces.append('<p style="margin:4px 0;line-height:1.8">'
                                  + ("<strong>" + label + "</strong>" if label else "")
                                  + _render_inline(cell, images) + "</p>")
                pieces.append("</section>")
        else:
            pieces.append('<hr style="border-top:1px solid #dce4e9;margin:24px 0">')
    return "".join(pieces)


def markdown_to_html(text, *, assets, tables_as_cards=True):
    """Render supported Markdown with authorized ``asset:<id>`` images only.

    ``assets`` is the same WeChat manifest accepted by ``validate_assets`` with
    absolute paths. It is revalidated; arbitrary Markdown paths/URLs are never read.
    Return values contain no approval, upload, or publication acknowledgement.
    """
    if type(tables_as_cards) is not bool:
        raise WorkflowError("markdown_invalid_options")
    blocks, ctx = _parse(text)
    if not isinstance(assets, list) or any(not isinstance(asset, dict) for asset in assets):
        raise WorkflowError("invalid_asset")
    for asset in assets:
        path = asset.get("path")
        if not isinstance(path, str) or not path.strip():
            raise WorkflowError("invalid_asset_file")
        if not Path(path).is_absolute():
            raise WorkflowError("absolute_asset_path_required")
    # Imports stay local: editorial and rendering consume this module in turn.
    from .editorial import validate_assets
    from .rendering import sanitize_html

    validate_assets(assets)
    manifest = {asset["id"]: asset for asset in assets}
    if any(asset_id not in manifest for asset_id in ctx.images):
        raise WorkflowError("markdown_asset_not_authorized")
    images = {}
    for asset_id in ctx.images:
        asset = manifest[asset_id]
        try:
            data = reject_symlink_path(asset["path"]).read_bytes()
        except (OSError, ValueError) as exc:
            if isinstance(exc, WorkflowError):
                raise
            raise WorkflowError("invalid_asset_file") from None
        if len(data) > 5_000_000 or hashlib.sha256(data).hexdigest() != asset["sha256"]:
            raise WorkflowError("asset_digest_mismatch")
        images[asset_id] = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
    if ctx.tables:
        ctx.add("warnings", "tables_rendered_as_cards" if tables_as_cards else "tables_rendered_as_labeled_rows")
    fragment = _render(blocks, images, tables_as_cards=tables_as_cards)
    return {"html": sanitize_html(fragment, allowed_image_sources=images.values()),
            "links": ctx.links, "image_ids": ctx.images, "block_count": ctx.blocks,
            "warnings": ctx.warnings, "plain_text": _plain(blocks)}
