"""Conservative best-effort mapping; never invent a source URL or a date."""
from __future__ import annotations

import hashlib
import html
import re
from typing import Any
from urllib.parse import urlsplit


def _rows(data: Any, depth: int = 0) -> list[Any] | None:
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and depth < 3:
        for key in ("items", "list", "articles", "notes", "results", "data"):
            if key in data:
                found = _rows(data[key], depth + 1)
                if found is not None:
                    return found
    return None


def _pick(data: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            if str(value).strip():
                return str(value).strip()
    return ""


def _text(value: str, limit: int) -> str:
    # Plain JSON output only. This is not an HTML sanitizer for a future UI.
    return " ".join(html.unescape(re.sub(r"<[^>]*>", "", value)).split())[:limit]


def normalize(source: str, data: Any, fetched_at: str) -> dict[str, Any]:
    rows = _rows(data)
    if rows is None:
        return {"status": "unrecognized", "items": [], "skipped": 0,
                "warning": "Unknown response shape; inspect --include-raw locally."}
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    skipped = duplicates = 0
    for row in rows[:50]:
        if not isinstance(row, dict):
            skipped += 1
            continue
        obj = row
        for key in ("object", "note_card", "note"):
            if isinstance(row.get(key), dict):
                obj = row[key]
                break
        question = obj.get("question")
        title = _pick(obj, "title", "display_title", "name")
        if not title and isinstance(question, dict):
            title = _pick(question, "title")
        excerpt = _pick(obj, "excerpt", "summary", "desc", "description", "digest")
        title, excerpt = _text(title, 300), _text(excerpt, 500)
        if not title and not excerpt:
            skipped += 1
            continue
        author = obj.get("author") or obj.get("user") or obj.get("nickname")
        if isinstance(author, dict):
            author = _pick(author, "name", "nickname", "nick_name")
        author = _text(author, 200) if isinstance(author, str) else ""
        url = html.unescape(_pick(obj, "url", "link", "article_url", "share_url"))
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password:
                url = ""
        except ValueError:
            url = ""
        source_id = _pick(obj, "id", "note_id", "article_id") or _pick(row, "id")
        identity = source_id or url or "\0".join((title, author, excerpt))
        key = hashlib.sha256(f"{source}\0{identity}".encode()).hexdigest()
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        items.append({
            "key": key, "source": source, "provider": "justoneapi",
            "source_id": source_id or None, "title": title, "url": url or None,
            "author": author or None, "excerpt": excerpt,
            "published_at_raw": _pick(obj, "publish_time", "published_at", "created_time", "time") or None,
            "fetched_at": fetched_at, "rights_status": "unknown",
            "verified": False, "primary": False, "review_status": "pending", "untrusted_source_content": True,
        })
    status = "empty" if not rows else "best_effort"
    if skipped:
        status = "partial" if items else "unrecognized"
    return {"status": status, "items": items, "skipped": skipped,
            "duplicates": duplicates, "truncated": len(rows) > 50,
            "warning": "Mapping is provisional; validate against live provider responses."}
