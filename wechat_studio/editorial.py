"""Independent rule review plus an explicit human checklist; similarity is only a signal."""

import hashlib
import re
import struct
import zlib
from difflib import SequenceMatcher

from .safety import (WorkflowError, aware_time, fingerprint, https_url,
                     reject_symlink_path, safe_id, screen_secrets)

CHECKLIST = ("facts", "timeliness", "attribution", "title_matches", "original_composition",
             "image_rights", "ai_label", "originality_declaration")
REVIEW_VERSION = "independent_rules_v2_pending_markdown"


_QUOTE_WRAPS = "「」“”\"'`‘’『』"


def matched_quote(quote, excerpt):
    """Return the excerpt slice a claim quotes, or None when it is not in the excerpt.

    Exact text wins. Wrapping quotation marks and collapsed whitespace still
    count when the remaining characters are a contiguous excerpt slice of at
    least 8 characters. A paraphrase is not a match.
    """
    if not isinstance(quote, str) or not isinstance(excerpt, str):
        return None
    if len(quote) >= 8 and quote in excerpt:
        return quote
    stripped = quote.strip().strip(_QUOTE_WRAPS).strip()
    if len(stripped) >= 8 and stripped in excerpt:
        return stripped
    compact = re.sub(r"\s+", "", stripped)
    if len(compact) < 8 or compact not in re.sub(r"\s+", "", excerpt):
        return None
    start = re.sub(r"\s+", "", excerpt).find(compact)
    seen, start_index = 0, None
    for index, char in enumerate(excerpt):
        if char.isspace():
            continue
        if seen == start:
            start_index = index
        seen += 1
        if seen == start + len(compact) and start_index is not None:
            return excerpt[start_index:index + 1]
    return None


def body_text(article):
    if article.get("body_format") == "markdown":
        from .markdown_import import markdown_plain_text
        return "\n".join(str(s.get("heading", "")) + "\n" + "\n".join(
            markdown_plain_text(p) for p in s.get("paragraphs", [])) for s in article.get("sections", []))
    return "\n".join(str(s.get("heading", "")) + "\n" + "\n".join(s.get("paragraphs", []))
                     for s in article.get("sections", []))


def content_hash(article):
    return fingerprint({k: v for k, v in article.items() if k not in ("id", "assets") } | {
        "assets": [{k: v for k, v in a.items() if k != "path"} for a in article.get("assets", [])]})


def validate_article(article):
    if not isinstance(article, dict):
        raise WorkflowError("invalid_article")
    screen_secrets(article)
    safe_id(article.get("id"))
    for k in ("title", "abstract", "author", "category"):
        if not isinstance(article.get(k), str) or not article[k].strip():
            raise WorkflowError("invalid_article")
    if len(article["title"]) > 64 or len(article["abstract"]) > 120:
        raise WorkflowError("title_or_abstract_too_long")
    if article.get("originality_declaration") is not False:
        raise WorkflowError("originality_declaration_requires_platform_review")
    if type(article.get("ai_assisted")) is not bool:
        raise WorkflowError("ai_provenance_required")
    if article.get("body_format", "plain") not in ("plain", "markdown"):
        raise WorkflowError("unsupported_body_format")
    sections = article.get("sections")
    if not isinstance(sections, list) or not 1 <= len(sections) <= 30:
        raise WorkflowError("invalid_sections")
    for s in sections:
        if (not isinstance(s, dict) or not isinstance(s.get("heading", ""), str)
                or not isinstance(s.get("paragraphs"), list) or not s["paragraphs"]
                or any(not isinstance(p, str) or not p.strip() for p in s["paragraphs"])):
            raise WorkflowError("invalid_sections")
    for key in ("sources", "claims", "assets"):
        if not isinstance(article.get(key), list):
            raise WorkflowError("invalid_article")
        if len(article[key]) > {"sources": 50, "claims": 200, "assets": 20}[key]:
            raise WorkflowError("article_too_large")
        if any(not isinstance(item, dict) for item in article[key]):
            raise WorkflowError("invalid_article")
    if any(not isinstance(asset.get("path"), str) or not asset["path"].strip()
           for asset in article["assets"]):
        raise WorkflowError("invalid_asset_file")
    if len(body_text(article)) > 20_000:
        raise WorkflowError("article_too_large")
    return article


def _validate_png(data):
    """Bounded baseline PNG validation, without adding a partial general image decoder.

    Accept only non-interlaced 8-bit grayscale/RGB/grayscale-alpha/RGBA PNGs with
    IHDR, contiguous IDAT and IEND chunks. Other encodings and metadata chunks need
    a separately verified decoder. No metadata, including AI labels, is removed.
    """
    position, width, height, channels = 8, None, None, None
    compressed, seen_end = [], False
    while position < len(data):
        if len(data) - position < 12:
            raise WorkflowError("invalid_png")
        size = struct.unpack_from("!I", data, position)[0]
        end = position + size + 12
        if end > len(data):
            raise WorkflowError("invalid_png")
        kind = data[position + 4:position + 8]
        body = data[position + 8:position + 8 + size]
        crc = struct.unpack_from("!I", data, position + 8 + size)[0]
        if zlib.crc32(kind + body) & 0xffffffff != crc:
            raise WorkflowError("invalid_png")
        if width is None and kind != b"IHDR":
            raise WorkflowError("invalid_png")
        if kind == b"IHDR":
            if width is not None or size != 13:
                raise WorkflowError("invalid_png")
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                "!2I5B", body)
            if depth != 8 or color not in (0, 2, 4, 6) or interlace != 0:
                raise WorkflowError("image_decoder_unavailable")
            if compression != 0 or filtering != 0 or not width or not height:
                raise WorkflowError("invalid_png")
            channels = {0: 1, 2: 3, 4: 2, 6: 4}[color]
            if (width > 8192 or height > 8192 or width * height > 12_000_000
                    or height * (1 + width * channels) > 32_000_000):
                raise WorkflowError("image_dimensions_exceeded")
        elif kind == b"IDAT":
            compressed.append(body)
        elif kind == b"IEND":
            if size != 0 or not compressed or end != len(data):
                raise WorkflowError("invalid_png")
            seen_end = True
        else:
            # Fail closed on unsupported ancillary metadata as well as unknown critical
            # chunks; compressed metadata would otherwise need its own decode budget.
            raise WorkflowError("image_decoder_unavailable")
        position = end
    if not seen_end:
        raise WorkflowError("invalid_png")
    expected = height * (1 + width * channels)
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(b"".join(compressed), expected + 1)
    except zlib.error:
        raise WorkflowError("invalid_png") from None
    if (len(raw) != expected or not decoder.eof or decoder.unconsumed_tail
            or decoder.unused_data):
        raise WorkflowError("invalid_png")
    row_size = 1 + width * channels
    if any(raw[offset] > 4 for offset in range(0, expected, row_size)):
        raise WorkflowError("invalid_png")


def validate_assets(assets):
    if not isinstance(assets, list) or any(not isinstance(a, dict) for a in assets):
        raise WorkflowError("invalid_asset")
    if len(assets) > 20:
        raise WorkflowError("too_many_assets")
    if not assets or sum(a.get("role") == "cover" for a in assets) != 1:
        raise WorkflowError("one_cover_required")
    seen = set()
    for a in assets:
        safe_id(a.get("id"))
        if a["id"] in seen:
            raise WorkflowError("duplicate_asset")
        seen.add(a["id"])
        if a.get("role") not in ("cover", "inline"):
            raise WorkflowError("invalid_asset_role")
        if a.get("scope") != "wechat" or any(
            not isinstance(a.get(key), str) or not a[key].strip()
            for key in ("license_basis", "owner")
        ):
            raise WorkflowError("wechat_image_authorization_required")
        if a.get("license") not in ("self_created", "explicit_permission", "CC0", "CC-BY-4.0"):
            raise WorkflowError("image_license_unconfirmed")
        if a["license"] != "self_created" and not a.get("source_url"):
            raise WorkflowError("image_provenance_required")
        if a.get("source_url"):
            https_url(a["source_url"])
        if not isinstance(a.get("path"), str) or not a["path"].strip():
            raise WorkflowError("invalid_asset_file")
        p = reject_symlink_path(a["path"])
        if p.is_symlink() or not p.is_file() or p.stat().st_size > 5_000_000:
            raise WorkflowError("invalid_asset_file")
        data = p.read_bytes()
        if hashlib.sha256(data).hexdigest() != a.get("sha256"):
            raise WorkflowError("asset_digest_mismatch")
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            _validate_png(data)
        elif (data.startswith(b"\xff\xd8\xff") or data.startswith((b"GIF87a", b"GIF89a"))
              or data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
            raise WorkflowError("image_decoder_unavailable")
        else:
            raise WorkflowError("unsupported_image")
    return assets


def review_article(article, assets, cfg, now, history=()):
    from .planning import pending_content
    validate_article(article)
    blockers, warnings, manual = [], [], []
    text = body_text(article)
    if pending_content(article):
        blockers.append("unresolved_content_placeholder")
    length = len(re.sub(r"\s", "", text))
    if not cfg["body_min_chars"] <= length <= cfg["body_max_chars"]:
        blockers.append("body_length")
    if article["category"] not in cfg["categories"] or cfg["categories"][article["category"]] <= 0:
        blockers.append("category_disabled")
    if re.search(r"稳赚|保证收益|100%有效|绝对安全|零风险|包治|必赚", article["title"] + text):
        blockers.append("unsupported_promise")
    if re.search(r"投资|股票|证券|收益率|医疗|诊断|治疗|用药|处方|疾病|保险", article["title"] + text):
        manual.append("high_risk_subject")
    if re.search(r"我亲测|我实测|我的经历|我们测试了|亲身体验", text):
        manual.append("experience_claim_requires_records")
    sources = {}
    origins = set()
    for s in article["sources"]:
        try:
            sid = safe_id(s.get("id"))
            if sid in sources:
                raise WorkflowError("duplicate_source")
            https_url(s.get("url"))
            if any(not isinstance(s.get(key), str) or not s[key].strip()
                   for key in ("publisher", "origin_id", "title", "excerpt")):
                raise WorkflowError("source_attribution_missing")
            if type(s.get("primary")) is not bool or type(s.get("verified")) is not bool:
                raise WorkflowError("source_verification_required")
            retrieved = aware_time(s.get("retrieved_at"))
            if retrieved > now or (now - retrieved).total_seconds() > cfg["max_source_age_days"] * 86400:
                raise WorkflowError("source_reverification_required")
            if s.get("published_at"):
                published = aware_time(s["published_at"])
                if published > now:
                    raise WorkflowError("future_source")
                if article["category"] == "product_updates" and (
                    now - published).total_seconds() > cfg["max_source_age_days"] * 86400:
                    raise WorkflowError("stale_product_update")
            elif article["category"] == "product_updates":
                raise WorkflowError("update_date_required")
            kind = s.get("kind")
            cited_snippet = (kind == "platform_snippet"
                             and s.get("citation_basis") == "operator_accepted_platform_snippet")
            if (s.get("verified") is not True
                    or (kind not in ("primary_document", "original_reporting") and not cited_snippet)
                    or not s.get("excerpt")):
                raise WorkflowError("full_source_evidence_required")
            sources[sid] = s
            origins.add(s["origin_id"])
            if cited_snippet:
                manual.append("platform_snippet_not_independently_fetched")
        except (WorkflowError, TypeError, AttributeError):
            blockers.append("source_evidence_invalid")
    if not sources or not article["claims"]:
        blockers.append("insufficient_evidence")
    for claim in article["claims"]:
        if not isinstance(claim, dict):
            blockers.append("claim_unsupported")
            continue
        ids, quote = claim.get("source_ids"), claim.get("evidence_quote")
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(i, str) for i in ids)
                or not isinstance(quote, str) or len(quote) < 8
                or not isinstance(claim.get("text"), str) or not claim["text"].strip() or not any(
                    i in sources and sources[i].get("primary") is True
                    and matched_quote(quote, sources[i]["excerpt"]) for i in ids)):
            blockers.append("claim_unsupported")
        elif any(i not in sources for i in ids):
            blockers.append("claim_unsupported")
    try:
        validate_assets(assets)
    except (WorkflowError, TypeError, AttributeError) as ex:
        blockers.append(ex.code if isinstance(ex, WorkflowError) else "invalid_asset")
    similar = []
    for old in history:
        ratio = SequenceMatcher(None, re.sub(r"\s", "", text),
                                re.sub(r"\s", "", body_text(old))).ratio()
        if ratio >= .75:
            similar.append({"article_id": old["id"], "ratio": round(ratio, 3)})
    if similar:
        manual.append("similar_expression")
    warnings.extend(["similarity_is_not_compliance_proof", "human_fact_and_title_check_required",
                     "ai_label_and_originality_require_current_platform_confirmation"])
    return {"reviewer": REVIEW_VERSION, "simulation": True,
            "rule_passed": not blockers, "blockers": sorted(set(blockers)),
            "manual_flags": sorted(set(manual)), "warnings": warnings,
            "body_chars": length, "source_count": len(sources),
            "independent_origin_count": len(origins), "similarity": similar,
            "article_hash": content_hash(article), "reviewed_at": now.isoformat(),
            "human_checklist": list(CHECKLIST)}
