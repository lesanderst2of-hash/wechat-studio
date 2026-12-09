"""Import neutral snapshots; original-document reads require an explicit allowlist."""

import hashlib
from html.parser import HTMLParser

from .http_reader import PublicHTTPSReader
from .safety import WorkflowError, canonical, fingerprint, https_url, now_iso, screen_secrets


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "iframe", "object", "embed"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "iframe", "object", "embed"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def fetch_original(url, allowed_domains):
    """Explicit legacy reader using the same HTTPS boundary as structured collection.

    CLI callers additionally require the configuration switch and per-call flag.
    This function never elevates a successful document read into verified evidence.
    """
    reader = PublicHTTPSReader(allowed_domains, allow_network=True)
    response = reader.read(url)
    mime = response["content_type"].split(";", 1)[0].lower()
    if mime not in ("text/html", "text/plain", "text/markdown", "application/json"):
        raise WorkflowError("source_content_type")
    body = response["body"]
    text = body.decode("utf-8-sig")
    if mime == "text/html":
        parser = _Text()
        parser.feed(text)
        text = "\n".join(parser.parts)
    screen_secrets(text)
    return {"url": url, "retrieved_at": now_iso(), "published_at": None,
            "excerpt": text[:30_000], "document_sha256": hashlib.sha256(body).hexdigest(),
            "verified": False, "simulation": False, "network_calls": reader.network_calls,
            "dns_lookups": reader.dns_lookups,
            "verification_note": "retrieval_only_requires_human_attribution_and_fact_check"}


def collect_snapshot(store, items, cfg):
    """Input is source data only. Never imports X used/evaluated/status fields."""
    if not isinstance(items, list) or len(items) > 200:
        raise WorkflowError("invalid_candidates")
    count = 0
    with store.transaction() as db:
        for item in items:
            if not isinstance(item, dict):
                raise WorkflowError("invalid_candidate")
            screen_secrets(item)
            https_url(item.get("url"))
            category = item.get("category", "ai_tools")
            if category not in cfg["categories"]:
                raise WorkflowError("invalid_category")
            row = {k: item.get(k) for k in ("url", "title", "summary", "published_at", "publisher")}
            if not row["title"] or not isinstance(row["title"], str):
                raise WorkflowError("invalid_candidate")
            for key in ("source_id", "feed_url", "feed_item_url", "origin_id", "original_group",
                        "retrieved_at", "document_sha256"):
                if item.get(key) is not None:
                    if not isinstance(item[key], str) or not item[key].strip():
                        raise WorkflowError("invalid_candidate_provenance")
                    if key in ("feed_url", "feed_item_url"):
                        https_url(item[key])
                    row[key] = item[key]
            if "primary" in item:
                if type(item["primary"]) is not bool:
                    raise WorkflowError("invalid_candidate_provenance")
                row["primary"] = item["primary"]
            if "simulation" in item:
                if type(item["simulation"]) is not bool:
                    raise WorkflowError("invalid_candidate_provenance")
                row["simulation"] = item["simulation"]
            row.update(category=category, evidence_status="needs_original_document", verified=False)
            cur = db.execute("INSERT OR IGNORE INTO wc_topics VALUES(?,?,?,?)",
                             (fingerprint(row["url"]), category, canonical(row), now_iso()))
            count += cur.rowcount
    return {"imported": count, "consumption_state_shared": False}


def select_topic(store, cfg):
    """Configured proportions guide proposals only; outcomes never change them automatically."""
    import json

    rows = [dict(r) for r in store.db.execute("SELECT * FROM wc_topics ORDER BY created_at,id")]
    articles = store.all()
    counts = {k: 0 for k in cfg["categories"]}
    for article in articles:
        if article["state"] not in ("skipped", "review_failed"):
            counts[article["category"]] += 1
    total = sum(counts.values())
    eligible = [r for r in rows if cfg["categories"].get(r["category"], 0) > 0]
    # A topic remains available for another platform; this store records no global consumption.
    cited = {source.get("url") for article in articles for source in article["article"].get("sources", [])}
    for r in sorted(eligible, key=lambda r: (
        -(cfg["categories"][r["category"]] * (total + 1) - counts[r["category"]]),
        r["created_at"], r["id"])):
        topic = json.loads(r["payload"])
        if topic["url"] not in cited:
            return {"topic_id": r["id"], **topic}
    return None
