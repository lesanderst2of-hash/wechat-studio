"""Observed metrics retain nulls, scope and attribution; advice never rewrites config."""

import json
from collections import defaultdict
from datetime import datetime, timezone

from .safety import WorkflowError, aware_time, canonical, fingerprint, now_iso, safe_id, screen_secrets

METRICS = ("reads", "shares", "article_follows_attributed", "account_follows_delta")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_observation(store, row, current):
    if not isinstance(row, dict):
        raise WorkflowError("invalid_feedback")
    screen_secrets(row)
    safe_id(row.get("id"))
    observed = aware_time(row.get("observed_at"))
    if observed > current:
        raise WorkflowError("future_metric_observation")
    start, end = aware_time(row.get("period_start")), aware_time(row.get("period_end"))
    if end <= start or observed < end:
        raise WorkflowError("invalid_metric_period")
    if row.get("scope") not in ("article", "account") or not _text(row.get("measurement_method")):
        raise WorkflowError("metric_definition_required")
    if (not isinstance(row.get("definitions"), dict)
            or any(not _text(value) for value in row["definitions"].values())):
        raise WorkflowError("metric_definition_required")
    if row.get("attribution_basis") is not None and not _text(row["attribution_basis"]):
        raise WorkflowError("attribution_unconfirmed")
    clean = dict(row)
    for k in METRICS:
        value = row.get(k)
        if value is not None and (type(value) is not int or (value < 0 and k != "account_follows_delta")):
            raise WorkflowError("invalid_metric_value")
        if value is not None and not _text(row["definitions"].get(k)):
            raise WorkflowError("metric_definition_required")
        clean[k] = value
    article_id = row.get("article_id")
    if row["scope"] == "article":
        store.get(safe_id(article_id))
        if row.get("account_follows_delta") is not None:
            raise WorkflowError("account_change_not_article_attribution")
        if row.get("article_follows_attributed") is not None and not _text(row.get("attribution_basis")):
            raise WorkflowError("attribution_unconfirmed")
        platform = row.get("platform_article_id")
        if (row.get("simulation") is not False or not isinstance(platform, str)
                or not platform.strip() or platform != platform.strip() or len(platform) > 200
                or any(ord(c) < 32 or ord(c) == 127 for c in platform)):
            raise WorkflowError("real_metric_identity_required")
    elif article_id is not None or any(row.get(k) is not None for k in METRICS[:-1]):
        raise WorkflowError("account_change_not_article_attribution")
    return clean


def import_feedback(store, row, *, now=None):
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise WorkflowError("ambiguous_time")
    clean = _validate_observation(store, row, current)
    row, article_id = clean, clean.get("article_id")
    platform = row.get("platform_article_id")
    raw = canonical(clean)
    with store.transaction() as db:
        if row["scope"] == "article":
            # One local article corresponds to one explicitly recorded platform identity.
            # Neither changing an ID nor binding one platform ID twice adds a sample.
            for stored in db.execute("SELECT payload FROM wc_feedback WHERE article_id IS NOT NULL"):
                try:
                    prior = _validate_observation(store, json.loads(stored[0]), current)
                except (WorkflowError, TypeError, ValueError, KeyError, AttributeError):
                    # Invalid historical rows neither establish an identity binding nor
                    # prevent the operator from importing a valid observation.
                    continue
                if prior.get("scope") != "article":
                    continue
                if prior["article_id"] == article_id and prior.get("platform_article_id") != platform:
                    raise WorkflowError("article_platform_identity_conflict")
                if prior.get("platform_article_id") == platform and prior["article_id"] != article_id:
                    raise WorkflowError("platform_article_identity_conflict")
        old = db.execute("SELECT payload FROM wc_feedback WHERE id=?", (row["id"],)).fetchone()
        if old and old[0] != raw:
            raise WorkflowError("feedback_id_conflict")
        db.execute("INSERT OR IGNORE INTO wc_feedback VALUES(?,?,?,?)",
                   (row["id"], article_id, raw, row["observed_at"]))
    return clean


def recommendations(store, cfg, *, now=None):
    # Recheck persisted data as well: older versions may have admitted conflicts or future dates.
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise WorkflowError("ambiguous_time")
    articles, invalid_count, future_count = [], 0, 0
    for stored in store.db.execute("SELECT payload FROM wc_feedback"):
        try:
            row = _validate_observation(store, json.loads(stored[0]), current)
        except WorkflowError as ex:
            if ex.code == "future_metric_observation":
                future_count += 1
            else:
                invalid_count += 1
            continue
        except (TypeError, ValueError, KeyError, AttributeError):
            invalid_count += 1
            continue
        if row["scope"] == "article" and row.get("simulation") is False:
            articles.append(row)
    local_platforms, platform_locals = defaultdict(set), defaultdict(set)
    for r in articles:
        local_platforms[r["article_id"]].add(r["platform_article_id"])
        platform_locals[r["platform_article_id"]].add(r["article_id"])
    conflicts = {aid for aid, pids in local_platforms.items() if len(pids) != 1}
    for aids in platform_locals.values():
        if len(aids) != 1:
            conflicts.update(aids)
    latest = {}
    for r in sorted(articles, key=lambda r: (aware_time(r["observed_at"]), r["id"])):
        if r["article_id"] not in conflicts:
            latest[r["article_id"]] = r
    latest = {key: r for key, r in latest.items()
              if any(r.get(k) is not None for k in METRICS[:-1])}
    groups = defaultdict(list)
    comparable = defaultdict(list)
    for r in latest.values():
        groups[store.get(r["article_id"])["category"]].append(r)
        signature = fingerprint({"method": r["measurement_method"],
                                 "definitions": r["definitions"],
                                 "window_seconds": (aware_time(r["period_end"]) -
                                                    aware_time(r["period_start"])).total_seconds()})
        comparable[signature].append(r)
    count = len(latest)
    comparable_count = max((len(group) for group in comparable.values()), default=0)
    enough = comparable_count >= cfg["feedback_min_samples"]
    advice = ["补齐同口径观察窗口和缺失指标；空值表示未获得。",
              "账号关注变化不能归因单篇；重复快照只算一篇样本。"]
    if conflicts or future_count or invalid_count:
        advice.append("存在身份绑定冲突、未来时间或无效历史记录，已排除；请人工核对原始数据。")
    if enough:
        advice.append("样本达到讨论门槛；人工核对时间窗口、分组和归因后再讨论比例，仍不自动修改。")
    else:
        advice.append("样本不足，继续积累真实数据，保持选题比例。")
    return {"generated_at": now_iso(), "status": "review_ready" if enough else "collecting",
            "article_samples": count, "required_samples": cfg["feedback_min_samples"],
            "largest_comparable_group": comparable_count,
            "excluded_identity_conflicts": len(conflicts),
            "excluded_future_observations": future_count,
            "invalid_legacy_observations": invalid_count,
            "category_samples": {k: len(v) for k, v in groups.items()},
            "observations": list(latest.values()), "advice": advice,
            "configuration_changed": False, "automatic_adjustment": False}
