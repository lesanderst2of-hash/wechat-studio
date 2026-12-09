"""Configurable topic directions for the daily draft batch.

Hot leads are kept only when a title or excerpt contains one of the direction
keywords. Selection rotates across directions so one batch does not fill up
with a single theme. TikHub itself is not called from this module.
"""

from .safety import WorkflowError, screen_secrets


DEFAULT_DIRECTIONS = (
    {"label": "容貌焦虑", "keywords": ["容貌焦虑", "外貌焦虑"], "weight": 1},
    {"label": "情商", "keywords": ["情商"], "weight": 1},
    {"label": "赚钱", "keywords": ["赚钱", "搞钱"], "weight": 1},
    {"label": "以小搏大", "keywords": ["以小搏大"], "weight": 1},
    {"label": "美妆", "keywords": ["美妆"], "weight": 1},
    {"label": "营养", "keywords": ["营养"], "weight": 1},
    {"label": "面试", "keywords": ["面试"], "weight": 1},
    {"label": "领导器重", "keywords": ["领导器重"], "weight": 1},
    {"label": "女性向封建迷信", "keywords": ["女性向封建迷信", "封建迷信"], "weight": 1,
     "angle": "从女性视角解读或破除，不把迷信写成灵验建议。"},
    {"label": "四六级/大学生", "keywords": ["四六级", "大学生"], "weight": 1},
    {"label": "信息差", "keywords": ["信息差"], "weight": 1},
)


def normalize_directions(value):
    """Accept the default objects or a short string label. Reject anything else."""
    if not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise WorkflowError("invalid_config")
    normalized, labels = [], set()
    for item in value:
        if isinstance(item, str):
            item = {"label": item, "keywords": [item], "weight": 1}
        if not isinstance(item, dict) or set(item) - {"label", "keywords", "keyword", "weight", "angle"}:
            raise WorkflowError("invalid_config")
        label = item.get("label")
        if (not isinstance(label, str) or any(char in label for char in "\x00\n\r")
                or not 1 <= len(label.strip()) <= 40):
            raise WorkflowError("invalid_config")
        label = label.strip()
        if label in labels:
            raise WorkflowError("invalid_config")
        labels.add(label)
        if "keywords" in item:
            keywords = item["keywords"]
        elif "keyword" in item:
            keywords = [item["keyword"]]
        else:
            keywords = [label]
        if not isinstance(keywords, list) or not 1 <= len(keywords) <= 8:
            raise WorkflowError("invalid_config")
        clean = []
        for keyword in keywords:
            if (not isinstance(keyword, str) or any(char in keyword for char in "\x00\n\r")
                    or not 1 <= len(keyword.strip()) <= 40):
                raise WorkflowError("invalid_config")
            keyword = keyword.strip()
            if keyword not in clean:
                clean.append(keyword)
        weight = item.get("weight", 1)
        if (type(weight) not in (int, float) or isinstance(weight, bool)
                or weight != weight or not 0 < weight <= 100):
            raise WorkflowError("invalid_config")
        row = {"label": label, "keywords": clean, "weight": weight}
        if "angle" in item and item["angle"] is not None:
            angle = item["angle"]
            if (not isinstance(angle, str) or any(char in angle for char in "\x00\n\r")
                    or not 1 <= len(angle.strip()) <= 200):
                raise WorkflowError("invalid_config")
            row["angle"] = angle.strip()
        screen_secrets(row)
        normalized.append(row)
    return normalized


def direction_search_plan(directions, sources):
    """Keywords and request count for one TikHub pass. No request is sent here."""
    normalized = normalize_directions(directions)
    if not isinstance(sources, (list, tuple)) or not sources:
        raise WorkflowError("direction_search_limit")
    unique = tuple(dict.fromkeys(sources))
    if any(not isinstance(source, str) or not source for source in unique):
        raise WorkflowError("direction_search_limit")
    keywords = [item["keywords"][0] for item in normalized]
    need = len(keywords) * len(unique)
    if need > 100:
        raise WorkflowError("direction_search_limit")
    return {"keywords": keywords, "sources": unique, "requests": need}


def score_lead(item, directions):
    """Best matching direction, or None when no keyword appears in the lead."""
    if not isinstance(item, dict):
        return None
    title = item.get("title") if isinstance(item.get("title"), str) else ""
    excerpt = item.get("excerpt") if isinstance(item.get("excerpt"), str) else ""
    best = None
    for direction in directions:
        for keyword in direction["keywords"]:
            in_title = keyword in title
            if not in_title and keyword not in excerpt:
                continue
            score = int(direction["weight"] * 100) * (3 if in_title else 1) + len(keyword)
            if best is None or score > best["score"]:
                best = {"label": direction["label"], "keyword": keyword,
                        "weight": direction["weight"], "score": score}
                if direction.get("angle"):
                    best["angle"] = direction["angle"]
    return best


def select_leads(items, directions, limit):
    """Drop outsiders, then take one lead per direction before filling leftovers."""
    normalized = normalize_directions(directions)
    if type(limit) is not int or limit < 0 or limit > 20:
        raise WorkflowError("invalid_daily_count")
    grouped = {item["label"]: [] for item in normalized}
    outsiders, seen = [], set()
    for item in items:
        url = item.get("url") if isinstance(item, dict) else None
        if url is not None:
            if url in seen:
                continue
            seen.add(url)
        match = score_lead(item, normalized)
        if match is None:
            outsiders.append(item)
            continue
        grouped[match["label"]].append((item, match))
    for bucket in grouped.values():
        bucket.sort(key=lambda pair: pair[1]["score"], reverse=True)
    chosen = []
    while len(chosen) < limit:
        grew = False
        for direction in normalized:
            bucket = grouped[direction["label"]]
            if bucket and len(chosen) < limit:
                chosen.append(bucket.pop(0))
                grew = True
        if not grew:
            break
    return chosen, outsiders
