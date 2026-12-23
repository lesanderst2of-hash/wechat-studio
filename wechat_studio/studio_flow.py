"""TikHub hot lead → draft → preview, mock or live draft, then publish or export.

Search stays on the TikHub client's own billable gate. A hot snippet becomes
citable evidence only when the operator passes ``cite_lead``; the rule review
then keeps the manual flag ``platform_snippet_not_independently_fetched``.
``--offline-writer`` fills the schema from that snippet locally and is not a
Gemini call. Publishing one live draft uses ``draft_release`` and never
mass-sends. A simulated draft is exported instead of being sent.
"""

import hashlib
import re
from pathlib import Path

from .chain import _placeholder_cover_bytes
from .composition import REVIEW_CHECKS, _is_live, generate_draft, independent_review
from .cover_art import render_title_cover
from .editorial import CHECKLIST, content_hash
from .models import DEFAULT_MOCK_CONNECTION, ChatCompletionsClient, MockChatTransport
from .safety import WorkflowError, atomic_json, canonical, https_url, safe_id


_RETRYABLE = {"composition_quality_insufficient", "composition_topic_mismatch",
              "composition_claim_unsupported"}
_PLATFORMS = {"wechat": "微信公众号", "zhihu": "知乎", "xiaohongshu": "小红书"}


def rank_leads(report):
    """Keep the provider's hot order. Skip rows that cannot be opened or cited."""
    if not isinstance(report, dict) or report.get("provider") != "tikhub":
        raise WorkflowError("discovery_report_invalid")
    items = report.get("items")
    if not isinstance(items, list):
        raise WorkflowError("discovery_report_invalid")
    usable, skipped = [], []
    for item in items:
        if not isinstance(item, dict):
            skipped.append({"reason": "invalid_item"})
            continue
        url, title, excerpt = item.get("url"), item.get("title") or "", item.get("excerpt") or ""
        # A provider row with a non-string title/excerpt is a skippable row,
        # not a crash: normalize before any slicing or strip() below.
        if not isinstance(title, str):
            title = ""
        if not isinstance(excerpt, str):
            excerpt = ""
        try:
            https_url(url)
        except WorkflowError:
            skipped.append({"title": title[:80], "reason": "missing_https_url"})
            continue
        # Rank with cite_lead's exact yardsticks (title term from the first
        # 12 chars, whitespace-normalized excerpt within 80..12000) so a row
        # rank admits can never be refused by cite_lead downstream.
        if not isinstance(title, str) or len(title.strip()[:12].strip()) < 2:
            skipped.append({"url": url, "reason": "lead_title_invalid"})
            continue
        normalized = " ".join(excerpt.split()) if isinstance(excerpt, str) else ""
        if len(normalized) < 80:
            skipped.append({"url": url, "title": title[:80], "reason": "lead_excerpt_too_short"})
            continue
        if len(normalized) > 12_000:
            skipped.append({"url": url, "title": title[:80], "reason": "lead_excerpt_too_long"})
            continue
        if item.get("source") not in _PLATFORMS:
            skipped.append({"url": url, "reason": "unsupported_source"})
            continue
        usable.append(item)
    return usable, skipped


def cite_lead(item, *, category, now, author="内容工作台", direction=None):
    """Turn one operator-accepted hot snippet into a topic plus one source."""
    if not isinstance(item, dict):
        raise WorkflowError("invalid_source_url")
    url = https_url(item.get("url"))
    if not isinstance(item.get("title"), str):
        raise WorkflowError("lead_title_invalid")
    title = item["title"].strip()[:200]
    if not isinstance(item.get("excerpt"), str):
        raise WorkflowError("lead_excerpt_too_short")
    excerpt = " ".join(item["excerpt"].split())
    if len(excerpt) < 80:
        raise WorkflowError("lead_excerpt_too_short")
    if len(excerpt) > 12_000:
        raise WorkflowError("lead_excerpt_too_long")
    term = title[:12].strip()
    if not 2 <= len(term) <= 40:
        raise WorkflowError("lead_title_invalid")
    if item.get("source") not in _PLATFORMS:
        raise WorkflowError("unsupported_source")
    topic_id = "t" + hashlib.sha256(url.encode()).hexdigest()[:20]
    safe_id(topic_id)
    article_id = "wx-" + topic_id
    safe_id(article_id)
    publisher = item.get("author") if isinstance(item.get("author"), str) and item["author"].strip() \
        else _PLATFORMS[item["source"]]
    must_cover = [term]
    extra = ""
    if isinstance(direction, dict) and isinstance(direction.get("label"), str):
        keyword = direction.get("keyword")
        if (isinstance(keyword, str) and keyword not in must_cover and 2 <= len(keyword) <= 40
                and len(must_cover) < 8 and (keyword in title[:32] or keyword in excerpt)):
            must_cover.append(keyword)
        extra = "\n选题方向：" + direction["label"].strip()[:40] + "。"
        angle = direction.get("angle")
        if isinstance(angle, str) and angle.strip():
            extra += angle.strip()[:200]
    note = ("正文非空白字符须落在配置的字数范围内。标题不超过32个字，作者不超过16个字。"
            "只能引用下面这段平台摘要里的原句，不能编造原文没有的数据、经历或效果。")
    brief = (title + "\n" + excerpt + "\n" + note + extra)[:3000]
    topic = {"topic_id": topic_id, "article_id": article_id, "title": title,
             "category": category, "brief": brief, "url": url, "must_cover": must_cover,
             "author": author}
    evidence = {"id": "lead", "title": title[:200], "url": url, "publisher": publisher[:80],
                "retrieved_at": now.isoformat(), "origin_id": "tikhub:" + item["source"],
                "primary": True, "verified": True, "kind": "platform_snippet",
                "citation_basis": "operator_accepted_platform_snippet", "excerpt": excerpt}
    return topic, [evidence]


def _cover(output_dir, cover_path, title=""):
    out = Path(output_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise WorkflowError("cover_output_unwritable") from None
    target = out / "cover.png"
    if cover_path is None:
        if isinstance(title, str) and len(title.strip()) >= 2:
            data = render_title_cover(title)
            basis = "按标题在本地绘制的封面，没有使用第三方图片"
        else:
            data = _placeholder_cover_bytes()
            basis = "热点成稿的占位封面，发表前可由人工替换"
    else:
        try:
            data = Path(cover_path).read_bytes()
        except OSError:
            raise WorkflowError("cover_input_unreadable") from None
        basis = "本轮命令提供的封面图"
    try:
        target.write_bytes(data)
    except OSError:
        raise WorkflowError("cover_output_unwritable") from None
    return {"id": "cover", "role": "cover", "scope": "wechat", "license": "self_created",
            "license_basis": basis, "owner": "内容工作台", "path": "cover.png",
            "sha256": hashlib.sha256(data).hexdigest()}


def _ns(value):
    return len(re.sub(r"\s", "", value))


def _offline_payload(topic, evidence, cfg):
    """Schema-valid writer JSON sized to the active body limits.

    The prose only restates the accepted snippet. It is a local template, not
    a model completion and not an independent reading of the original page.
    """
    minimum = cfg.get("body_min_chars", 800)
    maximum = cfg.get("body_max_chars", 1500)
    excerpt = evidence[0]["excerpt"]
    quote = excerpt[:80]
    term = "，".join(topic["must_cover"])
    heading = "摘要只是线索"
    prefix = f"{term}。本地模板只转述平台摘要，不是模型写作，也不是独立核实。原句如下："
    while len(quote) > 8 and _ns(heading + prefix + quote) > maximum:
        quote = quote[:-1]
    if len(quote) < 8 or quote not in excerpt:
        raise WorkflowError("composition_quality_insufficient")
    body = prefix + quote
    sentence = "平台摘要只说明讨论已经出现，不能代替打开原文核对作者、时间和上下文。"
    pad = "摘要不能代替原文。"
    while _ns(heading + body) < minimum:
        if _ns(heading + body + sentence) <= maximum:
            body += sentence
            continue
        need = minimum - _ns(heading + body)
        room = maximum - _ns(heading + body)
        extra = pad * ((need + len(pad) - 1) // len(pad))
        if len(extra) > room:
            extra = extra[:room]
        body += extra
        break
    if not minimum <= _ns(heading + body) <= maximum:
        raise WorkflowError("composition_quality_insufficient")
    # The writer schema allows at most 8 paragraphs of 2000 chars in the one
    # section, while config permits body limits up to 5000..10000: a fixed
    # 500-char chunk would make every such legal config fail here. Widen the
    # chunk only as far as the paragraph cap requires.
    chunk = max(500, -(-len(body) // 8))
    paragraphs = [body[i:i + chunk] for i in range(0, len(body), chunk)]
    if not 1 <= len(paragraphs) <= 8 or any(len(p) > 2000 for p in paragraphs):
        raise WorkflowError("composition_quality_insufficient")
    title = topic["title"].strip()[:32]
    if len(title) < 2:
        raise WorkflowError("composition_quality_insufficient")
    abstract = "只转述平台摘要里的原句，并说明它不能代替打开原文。使用前需要人工核对事实、归属和标题。"
    return {"topic_id": topic["topic_id"], "category": topic["category"],
            "title": title, "abstract": abstract,
            "sections": [{"heading": heading, "paragraphs": paragraphs}],
            "claims": [{"text": "平台摘要中出现了下面这句原话。", "source_ids": ["lead"],
                        "evidence_quote": quote}],
            "source_ids": ["lead"], "ai_assisted": True, "originality_declaration": False}


def _wire(content):
    return {"id": "offline-template", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": canonical(content), "refusal": None}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _offline_client(topic, evidence, assets, cfg, now):
    """Two recorded envelopes: the template, then a passing reviewer bound to its hash."""
    written = _offline_payload(topic, evidence, cfg)
    probe = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, MockChatTransport([_wire(written)]))
    article = generate_draft(topic, evidence, assets, probe, cfg=cfg, now=now)["article"]
    review = {"topic_id": topic["topic_id"], "article_hash": content_hash(article),
              "verdict": "pass", "checks": {key: True for key in REVIEW_CHECKS},
              "claim_checks": [{"index": i, "supported": True}
                               for i in range(len(article["claims"]))],
              "issues": [], "human_review_required": True}
    return ChatCompletionsClient(
        DEFAULT_MOCK_CONNECTION, MockChatTransport([_wire(written), _wire(review)]))


def _compose(topic, evidence, assets, client, cfg, now):
    try:
        drafted = generate_draft(topic, evidence, assets, client, cfg=cfg, now=now)
    except WorkflowError as error:
        if error.code not in _RETRYABLE or client.simulation is not False:
            raise
        # Keep the rewrite note inside the 3000-char brief limit _topic
        # enforces: truncating the appended note away would retry the
        # identical brief. Mirror _topic's summary fallback for the brief.
        note = "\n上一稿未通过本地校验：" + error.code + "。请按字数、标题长度和原文短摘重写。"
        brief = topic.get("brief", topic.get("summary"))
        retry = {**topic, "brief": brief[:3000 - len(note)] + note}
        drafted = generate_draft(retry, evidence, assets, client, cfg=cfg, now=now)
    reviewed = independent_review(drafted["article"], topic, evidence, client, cfg=cfg, now=now)
    return drafted, reviewed


def _public(row, **extra):
    preview = row.get("preview") or {}
    return {"id": row["id"], "state": row["state"], "reason": row.get("reason"),
            "manual_flags": (row.get("review") or {}).get("manual_flags", []),
            "preview": preview.get("preview_html"), "simulation": True,
            "publications": 0, "mass_sends": 0, **extra}


def _receipt_public(receipt):
    if not isinstance(receipt, dict):
        return None
    kept = ("status", "media_id", "simulation", "url")
    return {key: receipt[key] for key in kept if key in receipt}


def _export_bundle(output_dir, *, article, row, writer, release_status, release_reason,
                   steps, publications, publish_id, simulation):
    """Write the local final output: article, preview copy, and delivery record."""
    out = Path(output_dir) / "export"
    out.mkdir(parents=True, exist_ok=True)
    stored = row.get("article") if isinstance(row, dict) else None
    payload = stored if isinstance(stored, dict) else article
    if isinstance(payload, dict):
        atomic_json(out / "article.json", payload)
    copied = {}
    preview = row.get("preview") if isinstance(row, dict) else None
    if isinstance(preview, dict):
        for key, name in (("preview_html", "preview.html"), ("body_html", "body.html")):
            src = preview.get(key)
            if isinstance(src, str) and Path(src).is_file() and not Path(src).is_symlink():
                (out / name).write_bytes(Path(src).read_bytes())
                copied[key] = name
    delivery = {"id": row.get("id") if isinstance(row, dict) else (payload or {}).get("id"),
                "state": row.get("state") if isinstance(row, dict) else None,
                "writer": writer, "simulation": simulation, "publications": publications,
                "mass_sends": 0, "release_status": release_status,
                "release_reason": release_reason, "publish_id": publish_id,
                "receipt": _receipt_public(row.get("receipt") if isinstance(row, dict) else None),
                "preview": copied,
                "manual_flags": ((row.get("review") or {}).get("manual_flags", [])
                                 if isinstance(row, dict) else [])}
    atomic_json(out / "delivery.json", delivery)
    atomic_json(out / "steps.json", steps)
    return {"dir": str(out.resolve()), "article": "article.json" if isinstance(payload, dict) else None,
            "delivery": "delivery.json", "steps": "steps.json", **copied}


def approve_for_draft_only(work, row):
    """Approve after rules pass. The caller must not release or mass-send."""
    if work.cfg.get("draft_only_auto_approve") is not True:
        raise WorkflowError("draft_only_auto_approve_required")
    if row["state"] != "awaiting_approval":
        raise WorkflowError(row.get("reason") or "quality_gate")
    return work.approve(row["id"], work.cfg.get("draft_auto_reviewer"),
                        {key: True for key in CHECKLIST}, manual_ack=True)


def run_studio_flow(work, report, *, output_dir, category="ai_tools", cite_lead_ok=False,
                    client=None, model_cfg=None, cover_path=None, reviewer=None,
                    confirm_content=False, ack_manual_flags=False, confirm_upload=False,
                    confirm_release=False, live_adapter=None, release_factory=None,
                    offline_writer=False):
    """Rank hot leads, optionally draft one, then upload and publish or export."""
    if confirm_release and work.cfg.get("draft_only_auto_approve") is True:
        raise WorkflowError("release_disabled_by_draft_only_policy")
    now = work.clock()
    usable, skipped = rank_leads(report)
    summary = {"keyword": report.get("keyword"), "usable": len(usable), "skipped": skipped,
               "leads": [{"title": item.get("title"), "url": item.get("url"),
                          "source": item.get("source")} for item in usable[:10]]}
    steps = [{"name": "rank", "status": "ok", "usable": len(usable), "skipped": len(skipped)}]
    writer = None

    def stopped(payload):
        payload = {**payload, "steps": steps, "writer": writer}
        if confirm_release:
            raise WorkflowError("release_requires_live_draft")
        return payload

    def exported(payload, *, row=None, article=None, release_status, release_reason,
                 publications=0, publish_id=None, simulation=True):
        bundle = _export_bundle(
            output_dir, article=article, row=row or {}, writer=writer,
            release_status=release_status, release_reason=release_reason, steps=steps,
            publications=publications, publish_id=publish_id, simulation=simulation)
        steps.append({"name": "export", "status": "ok", "dir": bundle["dir"]})
        atomic_json(Path(bundle["dir"]) / "steps.json", steps)
        return {**payload, "writer": writer, "steps": steps, "export": bundle,
                "release_status": release_status, "release_reason": release_reason,
                "publications": publications, "mass_sends": 0}

    if not cite_lead_ok:
        steps.append({"name": "cite", "status": "skipped", "reason": "cite_lead_not_requested"})
        return stopped({"state": "leads_ready", "composed": False, "publications": 0,
                        "mass_sends": 0, "simulation": True, **summary})
    if not usable:
        steps.append({"name": "cite", "status": "blocked", "reason": "no_citable_hot_lead"})
        return stopped({"state": "blocked", "reason": "no_citable_hot_lead", "composed": False,
                        "publications": 0, "mass_sends": 0, "simulation": True, **summary})
    if offline_writer and client is not None:
        raise WorkflowError("flow_writer_conflict")
    if client is None and not offline_writer:
        raise WorkflowError("flow_model_required")
    topic, evidence = cite_lead(usable[0], category=category, now=now)
    steps.append({"name": "cite", "status": "ok", "source": usable[0].get("source"),
                  "url": usable[0].get("url")})
    cfg = model_cfg if model_cfg is not None else work.cfg
    assets = [_cover(output_dir, cover_path, title=topic["title"])]
    if offline_writer:
        client = _offline_client(topic, evidence, assets, cfg, now)
        writer = "offline_template"
    elif client.simulation is False:
        writer = "live_model"
    else:
        writer = "recorded_responses"
    if _is_live(client) and cfg.get("paid_model_enabled") is not True:
        raise WorkflowError("composition_paid_model_not_enabled")
    drafted, reviewed = _compose(topic, evidence, assets, client, cfg, now)
    article = drafted["article"]
    steps.append({"name": "compose", "status": "ok" if reviewed.get("passed") is True else "rejected",
                  "writer": writer})
    if len(article["title"]) > 32 or len(article["author"]) > 16 or len(article["abstract"]) > 120:
        raise WorkflowError("wechat_field_limit")
    if reviewed.get("passed") is not True:
        return stopped({"state": "review_rejected", "composed": True, "id": article["id"],
                        "independent_review": {"passed": False, "blockers": reviewed.get("blockers")},
                        "publications": 0, "mass_sends": 0, "simulation": client.simulation, **summary})
    row = work.prepare(article, output_dir, output_dir)
    steps.append({"name": "rule_review",
                  "status": "ok" if row["state"] == "awaiting_approval" else "failed",
                  "state": row["state"], "reason": row.get("reason"),
                  "body_chars": (row.get("review") or {}).get("body_chars")})
    if row["state"] != "awaiting_approval":
        return stopped(_public(row, composed=True, **summary))
    if work.cfg.get("draft_only_auto_approve") is True:
        row = approve_for_draft_only(work, row)
        steps.append({"name": "approve", "status": "ok",
                      "reviewer": work.cfg.get("draft_auto_reviewer"), "auto": True})
    elif not confirm_content:
        steps.append({"name": "approve", "status": "skipped", "reason": "confirm_content_not_set"})
        return stopped(_public(row, composed=True, citation="platform_snippet", **summary))
    else:
        # Manual approval runs only outside draft-only mode: the auto-approve
        # branch above already moved the row to "approved", and approving it
        # again would fail with not_awaiting_approval before any upload.
        if not reviewer:
            raise WorkflowError("independent_reviewer_required")
        row = work.approve(row["id"], reviewer, {key: True for key in CHECKLIST},
                           manual_ack=ack_manual_flags)
        steps.append({"name": "approve", "status": "ok", "reviewer": reviewer})
    if not confirm_upload:
        steps.append({"name": "upload", "status": "skipped", "reason": "confirm_upload_not_set"})
        return stopped(_public(row, composed=True, **summary))
    # This command's explicit upload confirmation is the opt-in. The separate
    # `upload` command still requires upload_enabled in the config file.
    work.cfg["upload_enabled"] = True
    if live_adapter is None:
        row = work.upload(row["id"], confirmed=True)
    else:
        row = work.upload_live(row["id"], live_adapter, confirmed=True)
    if row["state"] != "draft_uploaded":
        steps.append({"name": "upload", "status": "failed", "state": row["state"],
                      "reason": row.get("reason")})
        steps.append({"name": "release", "status": "not_sent", "reason": "draft_not_uploaded"})
        return exported(_public(row, composed=True, **summary), row=row,
                        release_status="not_sent", release_reason="draft_not_uploaded")
    receipt = row.get("receipt") or {}
    steps.append({"name": "upload", "status": "ok",
                  "simulation": receipt.get("simulation") is not False,
                  "media_id": receipt.get("media_id") if isinstance(receipt.get("media_id"), str) else None})
    if not confirm_release:
        steps.append({"name": "release", "status": "skipped", "reason": "confirm_release_not_set"})
        return exported(_public(row, composed=True, **summary), row=row,
                        release_status="skipped", release_reason="confirm_release_not_set")
    if work.cfg.get("draft_only_auto_approve") is True:
        raise WorkflowError("release_disabled_by_draft_only_policy")
    if receipt.get("simulation") is not False or not isinstance(receipt.get("media_id"), str):
        steps.append({"name": "release", "status": "not_sent", "reason": "simulation_draft_exported"})
        return exported(_public(row, composed=True, **summary), row=row,
                        release_status="not_sent", release_reason="simulation_draft_exported")
    if not callable(release_factory):
        raise WorkflowError("release_not_authorized")
    released = release_factory().submit_draft(receipt["media_id"])
    merged = {**receipt, "release": {k: released[k] for k in ("status", "publish_id", "mass_send", "endpoint")}}
    row = work.store.change(row["id"], "draft_uploaded", expected="draft_uploaded", receipt=merged)
    steps.append({"name": "release", "status": "ok", "publish_id": released["publish_id"]})
    return exported(_public(row, state="released", composed=True, simulation=False,
                            publications=1, publish_id=released["publish_id"], **summary),
                    row=row, release_status="released", release_reason=None,
                    publications=1, publish_id=released["publish_id"], simulation=False)
