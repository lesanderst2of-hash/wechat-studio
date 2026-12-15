"""No model, scheduler or real upload is enabled implicitly."""

from copy import deepcopy
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .directions import DEFAULT_DIRECTIONS, normalize_directions
from .safety import WorkflowError, load_json, money, screen_secrets

DEFAULTS = {
    "mode": "mock", "schedule_enabled": False, "upload_enabled": False,
    "paid_model_enabled": False, "daily_candidate_limit": 5, "timezone": "Asia/Shanghai",
    "body_min_chars": 800, "body_max_chars": 1500, "max_source_age_days": 14,
    "categories": {"ai_tools": .5, "product_updates": .3, "project_intro": .2},
    "budget": {"per_article_usd": .1, "daily_usd": 1.5, "max_attempts": 3},
    "feedback_min_samples": 20, "source_allowed_domains": [], "draft_backend": "mock",
    "source_network_enabled": False,
    # Off until an operator opts in. When on, a passed rule review can be
    # approved for the draft box only; release and mass-send stay refused.
    "draft_only_auto_approve": False,
    "draft_auto_reviewer": "草稿箱自动审核",
    "alert_command": None,
    "topic_directions": list(DEFAULT_DIRECTIONS),
}


def settings(path=None, overrides=None, *, allow_paid_models=False):
    cfg = deepcopy(DEFAULTS)
    supplied = load_json(path) if path else (overrides or {})
    if not isinstance(supplied, dict) or set(supplied) - set(DEFAULTS):
        raise WorkflowError("invalid_config")
    for k, v in supplied.items():
        if isinstance(cfg[k], dict) and isinstance(v, dict):
            if set(v) - set(cfg[k]):
                raise WorkflowError("invalid_config")
            cfg[k].update(v)
        else:
            cfg[k] = v
    for k in ("schedule_enabled", "upload_enabled", "paid_model_enabled",
              "source_network_enabled", "draft_only_auto_approve"):
        if type(cfg[k]) is not bool:
            raise WorkflowError("invalid_config")
    reviewer = cfg["draft_auto_reviewer"]
    if (not isinstance(reviewer, str) or any(char in reviewer for char in "\x00\n\r")
            or not 1 <= len(reviewer.strip()) <= 32):
        raise WorkflowError("invalid_config")
    cfg["draft_auto_reviewer"] = reviewer.strip()
    screen_secrets(cfg["draft_auto_reviewer"])
    command = cfg["alert_command"]
    if command is not None:
        if (not isinstance(command, list) or not 1 <= len(command) <= 8
                or any(not isinstance(part, str) or not part or len(part) > 200
                       or any(char in part for char in "\x00\n\r") for part in command)):
            raise WorkflowError("invalid_config")
        if not command[0].startswith("/"):
            raise WorkflowError("invalid_config")
    if (cfg["mode"] != "mock" or cfg["schedule_enabled"]
            or (cfg["paid_model_enabled"] and allow_paid_models is not True)):
        raise WorkflowError("live_capability_unconfirmed")
    if cfg["draft_backend"] not in ("mock", "wechat_api_mock"):
        raise WorkflowError("draft_backend_unavailable")
    for k, minimum, maximum in (("daily_candidate_limit", 0, 20), ("body_min_chars", 1, 5000),
                               ("body_max_chars", 1, 10000), ("max_source_age_days", 1, 365),
                               ("feedback_min_samples", 20, 10000)):
        if type(cfg[k]) is not int or not minimum <= cfg[k] <= maximum:
            raise WorkflowError("invalid_config")
    if cfg["body_min_chars"] > cfg["body_max_chars"]:
        raise WorkflowError("invalid_config")
    try:
        ZoneInfo(cfg["timezone"])
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        # ZoneInfo raises ValueError (not ZoneInfoNotFoundError) for keys that
        # are not normalized relative paths, e.g. "..", "" or "/etc/passwd".
        raise WorkflowError("invalid_timezone") from None
    cats = cfg["categories"]
    if not isinstance(cats, dict) or set(cats) != set(DEFAULTS["categories"]):
        raise WorkflowError("invalid_categories")
    weights = [money(v) for v in cats.values()]
    if sum(weights) != 1_000_000:
        raise WorkflowError("invalid_categories")
    b = cfg["budget"]
    if not isinstance(b, dict):
        raise WorkflowError("invalid_config")
    money(b["daily_usd"])
    money(b["per_article_usd"])
    if type(b["max_attempts"]) is not int or not 1 <= b["max_attempts"] <= 10:
        raise WorkflowError("invalid_config")
    if not isinstance(cfg["source_allowed_domains"], list) or any(
        not isinstance(d, str) or not d or "/" in d for d in cfg["source_allowed_domains"]
    ):
        raise WorkflowError("invalid_config")
    cfg["topic_directions"] = normalize_directions(cfg["topic_directions"])
    return cfg
