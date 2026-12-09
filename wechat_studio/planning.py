"""Material → reader → angle → evidence outline, without a mandatory writing persona.

Workflow inspired by WorkBuddy cba04015 (see THIRD_PARTY_NOTICES.md), rewritten
for this project's evidence and human-review boundaries. No upstream prompts run.
"""

import copy
import re
from datetime import datetime, timezone

from .safety import WorkflowError, aware_time, canonical, fingerprint, safe_id, screen_secrets

PLAN_VERSION = "evidence-outline-v1"
MARKERS = re.compile(r"\[(?:📝|💬|🖼|📊|待补|待核实|待确认|TODO|TBD)[^\]]*\]|"
                     r"\{\{[^{}]+\}\}|\b(?:TODO|TBD)\b|【(?:待补|待核实|待确认)[^】]*】", re.I)
AUDIENCES = {
    "ai_tools": "需要判断工具是否适用的开发者与产品负责人",
    "product_updates": "需要理解更新内容及适用边界的产品使用者",
    "project_intro": "需要了解项目用途、限制和接入前提的读者",
}


def pending_content(article):
    """Inspect rendered/editorial content, excluding quoted source records and paths."""
    values = {k: article[k] for k in ("title", "abstract", "sections", "editorial_plan", "pending_items")
              if k in article}
    values["media_text"] = [{k: a[k] for k in ("alt", "caption") if k in a}
                            for a in article.get("assets", []) if isinstance(a, dict)]
    pending = bool(MARKERS.search(canonical(values)))
    if not isinstance(article.get("pending_items", []), list):
        return True
    for item in article.get("pending_items", []):
        if not isinstance(item, dict) or item.get("resolved") is not True:
            pending = True
    plan = article.get("editorial_plan")
    if isinstance(plan, dict) and (plan.get("ready_for_draft") is not True or plan.get("pending_items")):
        pending = True
    return pending


def _text(value, limit, code="invalid_editorial_plan"):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise WorkflowError(code)
    screen_secrets(value)
    return value.strip()


def build_editorial_plan(topic, evidence, *, supplied=None, cfg=None, now=None):
    """A zero-cost planning artifact. `ready` is not verification or upload approval."""
    if not isinstance(topic, dict) or not isinstance(evidence, list) or len(evidence) > 50:
        raise WorkflowError("invalid_editorial_plan")
    screen_secrets({"topic": topic, "evidence": evidence, "plan": supplied})
    cfg, now = cfg or {}, now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise WorkflowError("ambiguous_time")
    data = copy.deepcopy(supplied if supplied is not None else topic.get("editorial_plan", {}))
    if not isinstance(data, dict) or set(data) - {
        "version", "target_reader", "reader_question", "angle", "outline", "pending_items",
        "ready_for_draft", "source_ids", "stages", "limitations", "plan_hash",
    }:
        raise WorkflowError("invalid_editorial_plan")
    if data.get("version", PLAN_VERSION) != PLAN_VERSION:
        raise WorkflowError("invalid_editorial_plan")
    audience = _text(data.get("target_reader", topic.get("target_reader",
                     AUDIENCES.get(topic.get("category"), "需要了解该主题适用范围与限制的读者"))), 300)
    angle = _text(data.get("angle", topic.get("angle", topic.get("brief", topic.get("summary")))), 3000)
    question = _text(data.get("reader_question", topic.get("reader_question",
                     "这项内容解决什么问题，依据和适用边界是什么？")), 500)
    usable, pending = [], []
    for source in evidence:
        try:
            sid = safe_id(source.get("id"))
            age = (now - aware_time(source.get("retrieved_at"))).total_seconds()
            kind = source.get("kind")
            cited = (kind == "platform_snippet"
                     and source.get("citation_basis") == "operator_accepted_platform_snippet")
            valid = (source.get("verified") is True and source.get("primary") is True
                     and (kind in ("primary_document", "original_reporting") or cited)
                     and isinstance(source.get("excerpt"), str) and len(source["excerpt"].strip()) >= 80
                     and 0 <= age <= cfg.get("max_source_age_days", 14) * 86400)
            if valid:
                usable.append(sid)
        except (WorkflowError, AttributeError, TypeError):
            continue
    if len(set(usable)) != len(usable):
        raise WorkflowError("duplicate_plan_source")
    if not usable:
        pending.append({"id": "primary-evidence", "kind": "fact",
                        "description": "补充并核对能够支持主题的一手原文证据。"})
    outline = data.get("outline")
    if outline is None:
        terms = topic.get("must_cover", [])
        if not isinstance(terms, list) or len(terms) > 8:
            raise WorkflowError("invalid_editorial_plan")
        outline = [{"heading": _text(term, 80), "source_ids": list(usable)} for term in terms]
        if not outline:
            outline = [{"heading": _text(topic.get("title"), 200), "source_ids": list(usable)}]
    if not isinstance(outline, list) or not 1 <= len(outline) <= 12:
        raise WorkflowError("invalid_editorial_plan")
    checked = []
    for index, section in enumerate(outline):
        if not isinstance(section, dict) or set(section) - {"heading", "purpose", "source_ids"}:
            raise WorkflowError("invalid_editorial_plan")
        heading = _text(section.get("heading"), 200)
        purpose = _text(section.get("purpose", "围绕读者问题解释资料，区分已知事实与作者建议。"), 1000)
        ids = section.get("source_ids", [])
        if (not isinstance(ids, list) or any(not isinstance(s, str) or s not in usable for s in ids)
                or len(set(ids)) != len(ids)):
            raise WorkflowError("outline_source_unverified")
        if not ids:
            pending.append({"id": "outline-" + str(index + 1), "kind": "fact",
                            "description": "为提纲段落补充可核实证据，或删去不能支持的内容。"})
        checked.append({"heading": heading, "purpose": purpose, "source_ids": ids})
    declared = data.get("pending_items", [])
    if not isinstance(declared, list) or len(declared) > 30:
        raise WorkflowError("invalid_pending_items")
    for item in declared:
        if (not isinstance(item, dict) or set(item) != {"id", "kind", "description"}
                or item.get("kind") not in ("fact", "experience", "quote", "data", "image", "other")):
            raise WorkflowError("invalid_pending_items")
        checked_item = {"id": safe_id(item["id"]), "kind": item["kind"],
                        "description": _text(item["description"], 500)}
        existing = next((p for p in pending if p["id"] == checked_item["id"]), None)
        if existing is None:
            pending.append(checked_item)
        elif existing != checked_item:
            raise WorkflowError("invalid_pending_items")
    if len({p["id"] for p in pending}) != len(pending):
        raise WorkflowError("invalid_pending_items")
    if MARKERS.search(canonical({"audience": audience, "angle": angle, "question": question, "outline": checked})):
        pending.append({"id": "unresolved-marker", "kind": "other", "description": "处理规划中的待补标记。"})
    plan = {"version": PLAN_VERSION, "target_reader": audience, "reader_question": question,
            "angle": angle, "outline": checked, "source_ids": usable, "pending_items": pending,
            "ready_for_draft": not pending,
            "stages": ["material", "target_reader", "angle", "outline", "draft", "editor_check"],
            "limitations": ["planning_is_not_fact_verification_or_human_approval",
                            "no_mandatory_persona_question_number_table_or_exclusivity_ratio"]}
    plan["plan_hash"] = fingerprint(plan)
    return plan
