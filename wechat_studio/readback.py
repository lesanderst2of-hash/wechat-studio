"""Pure, conservative draft comparison. Reports contain hashes/counts, never content.

This is an independent implementation, not the upstream title/image-count check.
Safe presentation-only inline styles are ignored after validation; entities and
ordinary HTML whitespace are normalized. Paragraphs, links, ordered image identity
and alternative text remain significant. Code/preformatted whitespace is preserved.
This does not authenticate an account, authorize media or prove browser rendering.

One deliberate carve-out: ``show_cover_pic`` is send-only. Live verification on
2026-10-26 proved WeChat does not preserve the sent value for this account
(sent 1, read back 0), so a difference there is reported under ``drift`` and
never affects ``matched`` (operator decision, 2026-10-26). Every other field
remains strict.
"""

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from .adapter import InvalidPayload, _TAGS, _safe_style
from .safety import WorkflowError, canonical, fingerprint, https_url, screen_secrets

VERSION = "draft-readback-v3"
_VOID = frozenset({"img", "br", "hr"})
_BLOCK = frozenset({"section", "div", "p", "h1", "h2", "h3", "h4", "h5", "h6",
                    "blockquote", "pre", "ul", "ol", "li", "figure", "figcaption",
                    "table", "thead", "tbody", "tr", "th", "td"})
_FIELDS = ("title", "digest", "author", "thumb_media_id", "content_source_url",
           "show_cover_pic", "need_open_comment", "only_fans_can_comment")


class _Invalid(ValueError):
    pass


_MMBIZ_IMAGE_HOSTS = {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"}


def _canonical_image_url(value):
    """Canonical spelling of a WeChat material image URL, or None.

    Live-verified 2026-10-26: one material is spelled several ways —
    add_material returns http://mmbiz.qpic.cn/<kind>/<token>/0 while draft
    readback returns https://mmbiz.qpic.cn/<kind>/<token>/640?wx_fmt=... .
    The asset identity is the token path; the scheme, the trailing rendition
    size segment and the query are presentation, so they canonicalize away.
    Only the two mmbiz hosts qualify, over http or https, with no userinfo
    or port."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"http", "https"}
                or parts.hostname not in _MMBIZ_IMAGE_HOSTS
                or parts.username or parts.password or parts.port):
            return None
    except ValueError:
        return None
    path = parts.path
    head, _, last = path.rpartition("/")
    if last.isdigit():
        path = head
    if not path.strip("/"):
        return None
    return "https://" + parts.hostname + path


def _url(value, *, image=False):
    if image and isinstance(value, str) and re.fullmatch(r"mock-media://[a-f0-9]{32}", value):
        return value
    if image:
        canonical = _canonical_image_url(value)
        if canonical is not None:
            return canonical
    try:
        https_url(value)
    except (WorkflowError, TypeError, ValueError):
        raise _Invalid("unsafe_image" if image else "unsafe_url") from None
    if image and urlsplit(value).hostname not in _MMBIZ_IMAGE_HOSTS:
        raise _Invalid("external_image")
    return value


def _color(value, inherited, *, background=False):
    if value in {"inherit", "unset"}:
        return inherited
    if value == "transparent":
        if background:
            return inherited
        raise _Invalid("hidden_content_style")
    names = {"black": "000000", "white": "ffffff", "navy": "000080",
             "darkblue": "00008b", "darkgreen": "006400", "maroon": "800000",
             "purple": "800080", "teal": "008080", "green": "008000",
             "red": "ff0000", "yellow": "ffff00", "gray": "808080",
             "grey": "808080", "silver": "c0c0c0", "lime": "00ff00",
             "aqua": "00ffff", "fuchsia": "ff00ff"}
    if value in names:
        value = "#" + names[value]
    alpha = 1.0
    if re.fullmatch(r"#[a-f0-9]{3,4}|#[a-f0-9]{6}|#[a-f0-9]{8}", value):
        digits = value[1:]
        if len(digits) in {3, 4}:
            digits = "".join(character * 2 for character in digits)
        rgb = tuple(int(digits[index:index + 2], 16) for index in (0, 2, 4))
        if len(digits) == 8:
            alpha = int(digits[6:], 16) / 255
    else:
        match = re.fullmatch(r"rgba?\(([^()]*)\)", value)
        if not match:
            raise _Invalid("unverifiable_visibility_style")
        parts = re.split(r"\s*,\s*|\s+", match[1].strip().replace("/", " "))
        if len(parts) not in {3, 4}:
            raise _Invalid("unverifiable_visibility_style")
        try:
            rgb = tuple(float(part[:-1]) * 2.55 if part.endswith("%") else float(part)
                        for part in parts[:3])
            if len(parts) == 4:
                alpha = float(parts[3][:-1]) / 100 if parts[3].endswith("%") else float(parts[3])
        except ValueError:
            raise _Invalid("unverifiable_visibility_style") from None
        if any(not 0 <= channel <= 255 for channel in rgb) or not 0 <= alpha <= 1:
            raise _Invalid("unverifiable_visibility_style")
    if background and alpha == 0:
        return inherited
    # Blending against an unknown client surface cannot establish visibility.
    if alpha != 1:
        raise _Invalid("hidden_content_style" if alpha == 0 else "unverifiable_visibility_style")
    return rgb


def _length(value, font_size, *, unitless=False):
    match = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)(px|pt|em|rem|%)?", value)
    if not match or not match[2] and not unitless:
        raise _Invalid("unverifiable_visibility_style")
    number, unit = float(match[1]), match[2]
    return number * {None: 1, "px": 1, "pt": 4 / 3, "em": font_size,
                     "rem": 16, "%": font_size / 100}[unit]


def _contrast(first, second):
    def luminance(rgb):
        values = [channel / 255 for channel in rgb]
        values = [channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4
                  for channel in values]
        return sum(channel * weight for channel, weight in zip(values, (.2126, .7152, .0722)))

    a, b = sorted((luminance(first), luminance(second)))
    return (b + .05) / (a + .05)


def _style(value, inherited):
    try:
        _safe_style(value)
    except (InvalidPayload, TypeError):
        raise _Invalid("unsafe_style") from None
    rules, important_rules, declarations = {}, set(), []
    for entry in value.split(";"):
        key, separator, val = entry.partition(":")
        if separator:
            key, val = key.strip().lower(), val.strip().lower()
            important = re.search(r"\s*!\s*important\s*$", val) is not None
            val = re.sub(r"\s*!\s*important\s*$", "", val).strip()
            if "!" in val:
                raise _Invalid("unsafe_style")
            if ((key == "display" and val == "none")
                    or key in {"width", "height", "max-width", "max-height"}
                    and re.fullmatch(r"0(?:\.0+)?(?:px|pt|em|rem|%)?", val)):
                raise _Invalid("hidden_content_style")
            if key in {"margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
                       "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
                       "letter-spacing", "width", "height", "max-width", "max-height", "min-width"} \
                    and re.search(r"(?:^|\s)-\d", val):
                raise _Invalid("hidden_content_style")
            declarations.append((key, val))
            if key not in important_rules or important:
                rules[key] = val
                if important:
                    important_rules.add(key)
    context = dict(inherited)
    for key, val in declarations:
        if key in {"color", "background-color"}:
            _color(val, inherited[key], background=key == "background-color")
        elif key == "font-size":
            size = inherited["font-size"] if val in {"inherit", "unset"} else _length(val, inherited["font-size"])
            if not 10 <= size <= 96:
                raise _Invalid("hidden_content_style")
    if "font-size" in rules:
        val = rules["font-size"]
        context["font-size"] = inherited["font-size"] if val in {"inherit", "unset"} else _length(val, inherited["font-size"])
    for key in ("color", "background-color"):
        if key in rules:
            context[key] = _color(rules[key], inherited[key], background=key == "background-color")
    if "white-space" in rules and rules["white-space"] not in {
            "normal", "pre", "pre-wrap", "break-spaces", "nowrap", "inherit", "unset"}:
        raise _Invalid("unverifiable_visibility_style")
    for key, val in declarations:
        if key == "line-height":
            if val in {"inherit", "unset"}:
                line = inherited["line-height"]
            elif val == "normal":
                line = ("ratio", 1.2)
            elif re.fullmatch(r"\d+(?:\.\d*)?|\.\d+", val):
                line = ("ratio", _length(val, context["font-size"], unitless=True))
            else:
                line = ("px", _length(val, context["font-size"]))
            ratio = line[1] if line[0] == "ratio" else line[1] / context["font-size"]
            if not 1 <= ratio <= 4:
                raise _Invalid("hidden_content_style")
            if val == rules[key]:
                context["line-height"] = line
    # Only these bounded, visibility-checked presentation values may disappear.
    # Other accepted CSS remains semantic, so size/layout/font changes are not
    # silently treated as harmless merely because the upload sanitizer allows it.
    ignored = {"color", "background-color", "font-size", "line-height"}
    if rules.get("font-style") in {"normal", "italic", "oblique"}:
        ignored.add("font-style")
    if rules.get("font-weight") in {"normal", "bold", "400", "500", "600", "700", "800", "900"}:
        ignored.add("font-weight")
    if rules.get("white-space") in {"normal", "pre", "pre-wrap", "break-spaces"}:
        ignored.add("white-space")
    semantic = {key: val for key, val in rules.items() if key not in ignored}
    return rules.get("white-space") in {"pre", "pre-wrap", "break-spaces"}, semantic, context


class _Body(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "root", "attrs": {}, "children": [], "preserve": False,
                     "visibility": {"color": (0, 0, 0), "background-color": (255, 255, 255),
                                    "font-size": 16, "line-height": ("ratio", 1.2)}}
        self.stack, self.nodes = [self.root], 0
        self.images, self.links = [], []
        self.blocks = 0
        self._open_anchors = []
        self.unwrapped_external_links = 0

    def handle_starttag(self, tag, attrs):
        if tag not in _TAGS | {"div"} or len(self.stack) > 64:
            raise _Invalid("unsafe_or_unsupported_html")
        if len({key for key, _ in attrs}) != len(attrs):
            raise _Invalid("duplicate_attribute")
        values, preformatted = {}, False
        visibility = self.stack[-1]["visibility"]
        for key, value in attrs:
            if key not in {"style", "title", "alt", "src", "data-src", "href", "rel", "target", "width", "height"} or value is None:
                raise _Invalid("unsafe_attribute")
            if key == "style":
                preformatted, semantic, visibility = _style(value, visibility)
                if semantic:
                    values["style"] = tuple(sorted(semantic.items()))
            elif key == "src":
                if tag != "img":
                    raise _Invalid("unsafe_attribute")
                values[key] = _url(value, image=True)
            elif key == "data-src":
                # WeChat's readback serializer moves the image address to
                # data-src (lazy-load form) and drops src entirely.
                if tag != "img":
                    raise _Invalid("unsafe_attribute")
                values[key] = _url(value, image=True)
            elif key == "href":
                if tag != "a":
                    raise _Invalid("unsafe_attribute")
                values[key] = _url(value)
            elif key == "alt":
                if tag != "img":
                    raise _Invalid("unsafe_attribute")
                values[key] = value
            elif key in {"width", "height"}:
                if not re.fullmatch(r"[1-9][0-9]{0,3}%?", value):
                    raise _Invalid("unsafe_attribute")
                values[key] = value
            elif key == "target" and value not in {"_blank", "_self"}:
                raise _Invalid("unsafe_attribute")
            elif key == "rel" and not set(value.split()) <= {"noopener", "noreferrer", "nofollow"}:
                raise _Invalid("unsafe_attribute")
            elif key == "title":
                values[key] = value
        if tag == "img":
            data_src = values.pop("data-src", None)
            if data_src is not None and "src" in values and values["src"] != data_src:
                raise _Invalid("image_source_conflict")
            if "src" not in values:
                if data_src is None:
                    raise _Invalid("image_source_missing")
                values["src"] = data_src
            values.setdefault("alt", "")
            self.images.append((values["src"], values["alt"]))
        if tag == "a":
            self.links.append(values.get("href"))
        node = {"tag": {"b": "strong", "i": "em"}.get(tag, tag), "attrs": values,
                "children": [], "preserve": self.stack[-1]["preserve"] or preformatted or tag in {"pre", "code"},
                "visibility": visibility}
        if tag == "a":
            self._open_anchors.append((node, values.get("href")))
        self.stack[-1]["children"].append(node)
        self.nodes += 1
        if self.nodes > 20_000:
            raise _Invalid("body_structure_limit")
        if tag in _BLOCK:
            self.blocks += 1
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        tag = {"b": "strong", "i": "em"}.get(tag, tag)
        if len(self.stack) == 1 or self.stack[-1]["tag"] != tag:
            raise _Invalid("unbalanced_html")
        if tag == "a" and self._open_anchors:
            node, href = self._open_anchors.pop()
            # Live-verified 2026-10-26: WeChat strips EXTERNAL anchors at
            # draft ingestion for this account — the element is gone in
            # readback while its visible text is preserved verbatim.
            # Model exactly that: an external anchor unwraps to its
            # children and is reported later as drift, never silently.
            # Links to mp.weixin.qq.com itself stay strict links.
            if (isinstance(href, str)
                    and urlsplit(href).hostname != "mp.weixin.qq.com"):
                parent = self.stack[-2]
                if parent["children"] and parent["children"][-1] is node:
                    parent["children"][-1:] = node["children"]
                    self.unwrapped_external_links += 1
                    for index in range(len(self.links) - 1, -1, -1):
                        if self.links[index] == href:
                            del self.links[index]
                            break
        self.stack.pop()

    def handle_data(self, data):
        if data.strip():
            visibility = self.stack[-1]["visibility"]
            if _contrast(visibility["color"], visibility["background-color"]) < 4.5:
                raise _Invalid("hidden_or_low_contrast_text")
            line = visibility["line-height"]
            ratio = line[1] if line[0] == "ratio" else line[1] / visibility["font-size"]
            if not 1 <= ratio <= 4:
                raise _Invalid("hidden_content_style")
        data = data.replace("\r\n", "\n").replace("\r", "\n")
        if not self.stack[-1]["preserve"]:
            data = re.sub(r"\s+", " ", data)
        if data:
            children = self.stack[-1]["children"]
            if children and isinstance(children[-1], str):
                children[-1] += data
            else:
                children.append(data)

    def handle_comment(self, data):
        raise _Invalid("unsupported_html_comment")

    def handle_decl(self, decl):
        raise _Invalid("unsafe_or_unsupported_html")

    def unknown_decl(self, data):
        raise _Invalid("unsafe_or_unsupported_html")

    def handle_pi(self, data):
        raise _Invalid("unsafe_or_unsupported_html")

    def finish(self):
        self.close()
        if len(self.stack) != 1:
            raise _Invalid("unbalanced_html")
        return _normalize_node(self.root)


def _trim(children, *, left):
    if not children:
        return
    index = 0 if left else -1
    child = children[index]
    if isinstance(child, str):
        children[index] = child.lstrip() if left else child.rstrip()
        if not children[index]:
            children.pop(index)
            _trim(children, left=left)
    elif not child[3] and child[0] not in _VOID:
        _trim(child[2], left=left)


def _normalize_node(node):
    children = []
    for child in node["children"]:
        normalized = child if isinstance(child, str) else _normalize_node(child)
        # A span without semantic attributes is just a style/serialization wrapper.
        if not isinstance(normalized, str) and normalized[0] == "span" and not normalized[1] and not normalized[3]:
            items = normalized[2]
        else:
            items = [normalized]
        for item in items:
            if isinstance(item, str) and children and isinstance(children[-1], str):
                children[-1] = re.sub(r"\s+", " ", children[-1] + item) if not node["preserve"] else children[-1] + item
            else:
                children.append(item)
    if not node["preserve"] and node["tag"] in _BLOCK | {"root"}:
        _trim(children, left=True)
        _trim(children, left=False)
        children = [c for index, c in enumerate(children) if not (
            isinstance(c, str) and not c.strip() and (
                index and not isinstance(children[index - 1], str) and children[index - 1][0] in _BLOCK
                or index + 1 < len(children) and not isinstance(children[index + 1], str) and children[index + 1][0] in _BLOCK))]
    return [node["tag"], sorted(node["attrs"].items()), children, node["preserve"]]


def _prepare(payload):
    if not isinstance(payload, dict):
        raise _Invalid("invalid_payload")
    try:
        if len(canonical(payload).encode()) > 500_000:
            raise _Invalid("payload_limit")
        screen_secrets(payload)
    except (WorkflowError, TypeError, ValueError, RecursionError):
        raise _Invalid("invalid_or_sensitive_payload") from None
    for key in ("title", "digest", "author", "thumb_media_id", "content"):
        if not isinstance(payload.get(key), str):
            raise _Invalid("invalid_payload")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", payload[key]):
            raise _Invalid("invalid_text_control")
    for key in ("show_cover_pic", "need_open_comment", "only_fans_can_comment"):
        if key in payload and (type(payload[key]) is not int or payload[key] not in (0, 1)):
            raise _Invalid("invalid_payload")
    source = payload.get("content_source_url", "")
    if not isinstance(source, str):
        raise _Invalid("unsafe_url")
    if source:
        _url(source)
    parser = _Body()
    parser.feed(payload["content"])
    body = parser.finish()
    normalized = {key: payload.get(key, "" if key == "content_source_url" else None) for key in _FIELDS}
    normalized["content"] = body
    return normalized, {"body": fingerprint(body), "images": fingerprint(parser.images),
                        "links": fingerprint(parser.links),
                        "unwrapped_external_links": parser.unwrapped_external_links}, {
        "blocks": parser.blocks, "images": len(parser.images),
        "links": len(parser.links) + parser.unwrapped_external_links,
        "body_chars": len(re.sub(r"<[^>]*>", "", payload["content"]))}


def _raw_hash(payload):
    try:
        return fingerprint(payload)
    except (TypeError, ValueError, RecursionError, UnicodeError):
        return None


def compare_draft(expected, observed):
    """Compare reviewed payloads without IO, mutation, credentials or body in reports."""
    report = {"version": VERSION, "matched": False, "differences": [], "drift": [],
              "hashes": {"expected_raw": _raw_hash(expected), "observed_raw": _raw_hash(observed)},
              "statistics": {"expected": None, "observed": None}}
    prepared = {}
    for side, payload in (("expected", expected), ("observed", observed)):
        try:
            normalized, components, statistics = _prepare(payload)
            prepared[side] = normalized, components
            report["hashes"][side + "_normalized"] = fingerprint(normalized)
            report["hashes"][side + "_body"] = components["body"]
            report["statistics"][side] = statistics
        except _Invalid as error:
            report["differences"].append({"field": side, "reason": str(error)})
        except (ValueError, TypeError, RecursionError, UnicodeError):
            report["differences"].append({"field": side, "reason": "unsafe_or_invalid_payload"})
    if len(prepared) == 2:
        first, second = prepared["expected"], prepared["observed"]
        for field in _FIELDS:
            if first[0][field] != second[0][field]:
                if field == "show_cover_pic":
                    # Send-only flag (see module docstring): surface the drift
                    # with both flag values; never block the match on it.
                    report["drift"].append({"field": field, "reason": "value_changed",
                                             "expected": first[0][field],
                                             "observed": second[0][field]})
                else:
                    report["differences"].append({"field": field, "reason": "value_changed"})
        for field in ("body", "links", "images"):
            if first[1][field] != second[1][field]:
                report["differences"].append({"field": field, "reason": "content_or_order_changed"})
        unwrapped = (first[1]["unwrapped_external_links"],
                     second[1]["unwrapped_external_links"])
        if unwrapped != (0, 0):
            # The visible text matched; the platform dropped these link
            # destinations at ingestion. Surface the counts as drift —
            # visible in every receipt — rather than blocking the match.
            report["drift"].append({"field": "links",
                                    "reason": "external_anchors_unwrapped",
                                    "expected": unwrapped[0],
                                    "observed": unwrapped[1]})
    report["matched"] = not report["differences"]
    return report
