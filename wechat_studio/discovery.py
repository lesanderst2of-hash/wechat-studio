"""Import three-platform discovery results as unverified topic candidates.

The supported providers (Just One API, TikHub) both search wechat / zhihu /
xiaohongshu and emit the same report contract; discovery is discovery only.
This bridge lands their items in the same wc_topics pool collect_snapshot
maintains, stamped evidence_status="needs_original_document" and
verified=False, so the existing select / enrich / compose gates treat them
exactly like any other unverified lead. Nothing here verifies a fact, reads
an original document, or elevates an item into composition evidence; the
provider's raw publication-time text is deliberately NOT promoted into
published_at, because its format and meaning are unverified.
"""

from .safety import WorkflowError, https_url, screen_secrets
from .sources import collect_snapshot

_PLATFORMS = ("wechat", "zhihu", "xiaohongshu")
# provider name -> source_id prefix (origin_id keeps the full provider name)
_PROVIDERS = {"justoneapi": "justone", "tikhub": "tikhub"}


def import_discovery_results(store, report, cfg, *, category="ai_tools"):
    """Import a live justone_sources/tikhub_sources search report; returns counts."""
    if not isinstance(report, dict):
        raise WorkflowError("discovery_report_invalid")
    screen_secrets(report)
    if report.get("provider") not in _PROVIDERS or report.get("mode") != "live":
        # Dry-run output contains request plans, not results; refuse it by name
        # rather than silently importing nothing.
        raise WorkflowError("discovery_report_invalid")
    results = report.get("results")
    if not isinstance(results, list) or not results:
        raise WorkflowError("discovery_report_invalid")
    items, per_source = [], {}
    for result in results:
        if not isinstance(result, dict) or result.get("source") not in _PLATFORMS:
            raise WorkflowError("discovery_report_invalid")
        source = result["source"]
        bucket = per_source.setdefault(source, {"received": 0, "importable": 0,
                                                "skipped_no_url": 0, "failed": False})
        if result.get("ok") is not True:
            bucket["failed"] = True
            continue
        normalization = result.get("normalization")
        if not isinstance(normalization, dict) or not isinstance(normalization.get("items"), list):
            raise WorkflowError("discovery_report_invalid")
        for item in normalization["items"]:
            if not isinstance(item, dict):
                raise WorkflowError("discovery_report_invalid")
            bucket["received"] += 1
            url = item.get("url")
            try:
                https_url(url)
            except WorkflowError:
                # No URL (or not https): a lead the pipeline can never open or
                # verify, so it is counted and skipped, never stored.
                bucket["skipped_no_url"] += 1
                continue
            title = item.get("title") or (item.get("excerpt") or "")[:80]
            if not isinstance(title, str) or not title.strip():
                bucket["skipped_no_url"] += 1
                continue
            provider = item.get("provider")
            if provider not in _PROVIDERS:
                provider = report["provider"]
            items.append({
                "url": url, "title": title,
                "summary": item.get("excerpt") or None,
                "published_at": None,
                "publisher": item.get("author") or None,
                "category": category,
                "source_id": _PROVIDERS[provider] + ":" + source,
                "origin_id": provider + ":" + source,
                "retrieved_at": item.get("fetched_at"),
                "primary": False, "simulation": False})
            bucket["importable"] += 1
    imported = collect_snapshot(store, items, cfg)["imported"] if items else 0
    importable = sum(b["importable"] for b in per_source.values())
    return {"imported": imported, "duplicates_ignored": importable - imported,
            "received": sum(b["received"] for b in per_source.values()),
            "skipped_no_url": sum(b["skipped_no_url"] for b in per_source.values()),
            "per_source": per_source, "keyword": report.get("keyword"),
            "evidence_status": "needs_original_document", "verified": False}
