"""Pick several hot leads, draft them, and upload only to the WeChat draft box.

The command opts into mock or live draft upload. It never builds a release
client and never submits or broadcasts a draft. Auto-approval runs only when
``draft_only_auto_approve`` is on, and only after rule review has passed.
"""

import subprocess
from pathlib import Path

from .directions import select_leads
from .safety import WorkflowError, atomic_json, screen_secrets
from .studio_flow import (_compose, _cover, _offline_client, approve_for_draft_only,
                          cite_lead, rank_leads)


_STOP = {
    "daily_candidate_limit", "draft_only_auto_approve_required",
    "release_disabled_by_draft_only_policy", "quality_gate", "review_rejected",
    "wechat_field_limit", "independent_reviewer_required", "human_checklist_incomplete",
    "manual_review_required", "token_expired", "reconcile_before_retry",
    "candidate_id_conflict", "approval_required", "not_awaiting_approval",
    "topic_already_used",
}
_PREPARE_RETRY = {"local_generation_failed", "article_budget_exhausted", "daily_budget_exhausted"}


def dispatch_alert(command, alert_path):
    """Run an operator hook without a shell. The alert file path is the last argument."""
    if not command:
        return {"dispatched": False}
    if not isinstance(command, list) or not command:
        raise WorkflowError("invalid_alert_command")
    argv = [str(part) for part in command] + [str(alert_path)]
    if any(not part or any(char in part for char in "\x00\n\r") for part in argv):
        raise WorkflowError("invalid_alert_command")
    try:
        completed = subprocess.run(
            argv, shell=False, check=False, timeout=15,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return {"dispatched": True, "returncode": None}
    return {"dispatched": True, "returncode": completed.returncode}


def _requested(work, count):
    if count is None:
        return work.cfg["daily_candidate_limit"]
    if type(count) is not int or not 1 <= count <= 20:
        raise WorkflowError("invalid_daily_count")
    return count


def _existing(work, article_id):
    try:
        return work.store.get(article_id)
    except WorkflowError as error:
        if error.code != "candidate_not_found":
            raise
        return None


def _writer_client(work, topic, evidence, assets, cfg, client, offline_writer):
    if offline_writer:
        return _offline_client(topic, evidence, assets, cfg, work.clock()), "offline_template"
    if client is None:
        raise WorkflowError("flow_model_required")
    if client.simulation is False:
        return client, "live_model"
    return client, "recorded_responses"


def _one(work, item, *, output_dir, category, client, model_cfg, offline_writer,
         live_adapter, attempts, direction=None):
    topic, evidence = cite_lead(item, category=category, now=work.clock(), direction=direction)
    art_dir = Path(output_dir) / topic["article_id"]
    cfg = model_cfg if model_cfg is not None else work.cfg
    last = "unknown"
    for attempt in range(1, attempts + 1):
        try:
            row = _existing(work, topic["article_id"])
            if row is not None and row["state"] == "draft_uploaded":
                work.store.record_topic_use(topic["url"], topic["title"], work.day(), row["id"])
                return _uploaded(row, topic["url"], attempt), None
            if row is not None and row["state"] == "review_failed":
                raise WorkflowError("quality_gate")
            if row is not None and row["state"] == "skipped" and row.get("reason") in _PREPARE_RETRY:
                row = work.retry_prepare(row["id"], art_dir, confirmed=True)
            if row is None:
                assets = [_cover(art_dir, None, title=topic["title"])]
                writer, _name = _writer_client(
                    work, topic, evidence, assets, cfg, client, offline_writer)
                drafted, reviewed = _compose(topic, evidence, assets, writer, cfg, work.clock())
                article = drafted["article"]
                if (len(article["title"]) > 32 or len(article["author"]) > 16
                        or len(article["abstract"]) > 120):
                    raise WorkflowError("wechat_field_limit")
                if reviewed.get("passed") is not True:
                    raise WorkflowError("review_rejected")
                row = work.prepare(article, art_dir, art_dir)
            if row["state"] == "review_failed":
                raise WorkflowError("quality_gate")
            if row["state"] == "skipped":
                raise WorkflowError(row.get("reason") or "local_generation_failed")
            if row["state"] == "awaiting_approval":
                row = approve_for_draft_only(work, row)
            if row["state"] != "draft_uploaded":
                work.cfg["upload_enabled"] = True
                if live_adapter is None:
                    row = work.upload(row["id"], confirmed=True)
                else:
                    row = work.upload_live(row["id"], live_adapter, confirmed=True)
            if row["state"] != "draft_uploaded":
                raise WorkflowError(row.get("reason") or "upload_failed")
            work.store.record_topic_use(topic["url"], topic["title"], work.day(), row["id"])
            return _uploaded(row, topic["url"], attempt), None
        except WorkflowError as error:
            last = error.code
            if error.code in _STOP or attempt == attempts:
                return None, {"url": item.get("url"), "reason": last, "attempts": attempt}
    return None, {"url": item.get("url"), "reason": last, "attempts": attempts}


def _uploaded(row, url, attempt):
    receipt = row.get("receipt") or {}
    media = receipt.get("media_id")
    return {"id": row["id"], "url": url, "attempts": attempt,
            "media_id": media if isinstance(media, str) else None,
            "simulation": receipt.get("simulation") is not False}


def _safe(payload):
    try:
        screen_secrets(payload)
        return payload
    except WorkflowError:
        return {"day": payload.get("day"), "requested": payload.get("requested"),
                "uploaded_count": payload.get("uploaded_count"), "publications": 0,
                "mass_sends": 0, "simulation": payload.get("simulation"),
                "failed_count": len(payload.get("failed") or []), "redacted": True}


def _finish(work, output_dir, payload):
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    log = out / "daily.log"
    if log.is_symlink() or (out / "daily-result.json").is_symlink() or (out / "daily-alert.json").is_symlink():
        raise WorkflowError("symlink_output")
    alert = out / "daily-alert.json"
    short = payload["uploaded_count"] < payload["requested"] or bool(payload["failed"])
    payload["alert"] = str(alert.resolve()) if short else None
    payload["alert_dispatch"] = {"dispatched": False}
    payload["result"] = str((out / "daily-result.json").resolve())
    payload["log"] = str(log.resolve())
    if short:
        atomic_json(alert, _safe(payload))
        payload["alert_dispatch"] = dispatch_alert(work.cfg.get("alert_command"), alert)
    elif alert.exists() and not alert.is_symlink():
        alert.unlink()
    atomic_json(out / "daily-result.json", _safe(payload))
    stamp = work.clock().isoformat()
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            f"{stamp} requested={payload['requested']} uploaded={payload['uploaded_count']} "
            f"failed={len(payload['failed'])} publications=0 mass_sends=0\n")
    return _safe(payload) if _safe(payload).get("redacted") else payload


def run_daily_drafts(work, report, *, output_dir, count=None, category="ai_tools",
                     client=None, model_cfg=None, offline_writer=False, live_adapter=None):
    """Draft up to ``count`` new leads and upload them as drafts. Never publishes."""
    requested = _requested(work, count)
    limit = work.cfg["daily_candidate_limit"]
    base = {"day": work.day(), "requested": requested, "uploaded": [], "uploaded_count": 0,
            "failed": [], "skipped": [], "publications": 0, "mass_sends": 0,
            "simulation": live_adapter is None, "release": "disabled", "writer": None}
    if work.cfg.get("draft_only_auto_approve") is not True:
        base["state"] = "blocked"
        base["failed"] = [{"url": None, "reason": "draft_only_auto_approve_required", "attempts": 0}]
        return _finish(work, output_dir, base)
    if requested == 0:
        base["state"] = "blocked"
        base["failed"] = [{"url": None, "reason": "daily_candidate_limit", "attempts": 0}]
        return _finish(work, output_dir, base)
    if offline_writer and client is not None:
        raise WorkflowError("flow_writer_conflict")
    if client is None and not offline_writer:
        raise WorkflowError("flow_model_required")
    if client is not None and client.simulation is False:
        paid = model_cfg if model_cfg is not None else work.cfg
        if paid.get("paid_model_enabled") is not True:
            raise WorkflowError("composition_paid_model_not_enabled")
    usable, skipped = rank_leads(report)
    base["skipped"].extend({"url": item.get("url"), "reason": item.get("reason")}
                           if isinstance(item, dict) else {"reason": "invalid_item"}
                           for item in skipped)
    planned = min(requested, limit)
    if requested > limit:
        base["skipped"].append({"reason": "over_daily_limit", "count": requested - limit})
    fresh = []
    for item in usable:
        if work.store.topic_used(item["url"]):
            base["skipped"].append({"url": item["url"], "reason": "topic_already_used"})
            continue
        fresh.append(item)
    chosen, outsiders = select_leads(fresh, work.cfg["topic_directions"], planned)
    for item in outsiders:
        base["skipped"].append({"url": item.get("url") if isinstance(item, dict) else None,
                                "reason": "outside_topic_direction"})
    attempts = work.cfg["budget"]["max_attempts"]
    writer = "offline_template" if offline_writer else None
    for item, match in chosen:
        uploaded, failed = _one(
            work, item, output_dir=output_dir, category=category, client=client,
            model_cfg=model_cfg, offline_writer=offline_writer, live_adapter=live_adapter,
            attempts=attempts, direction=match)
        if writer is None and uploaded is not None:
            writer = "live_model" if client is not None and client.simulation is False \
                else "recorded_responses"
        if uploaded is None and writer is None and offline_writer:
            writer = "offline_template"
        if uploaded is not None:
            base["uploaded"].append(uploaded)
        else:
            base["failed"].append(failed)
    if writer is None:
        writer = "offline_template" if offline_writer else (
            "live_model" if client is not None and client.simulation is False
            else "recorded_responses" if client is not None else None)
    base["writer"] = writer
    base["uploaded_count"] = len(base["uploaded"])
    if base["failed"]:
        base["state"] = "partial" if base["uploaded"] else "blocked"
    elif base["uploaded_count"] == 0:
        base["state"] = "skipped"
    else:
        base["state"] = "draft_uploaded"
    return _finish(work, output_dir, base)
