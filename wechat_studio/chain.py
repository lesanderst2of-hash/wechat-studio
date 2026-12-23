"""One-command chain: discovery search -> topic pool -> read original -> draft.

This module only orchestrates existing gates; it grants nothing new. Search
stays inside the provider subpackage's own billable discipline, import lands
items as unverified leads, enrich reads through the collection transports
(mock by default; network only via the caller's explicit gates), and compose
runs the unchanged simulation-only pipeline. The first candidate whose
original can be read is composed exactly once; every earlier failure is
recorded in the returned report instead of being retried silently.
"""

import hashlib
import json
import struct
import zlib
from pathlib import Path

from .collection import enrich_topic
from .discovery import import_discovery_results
from .pipeline import generate_topic
from .safety import WorkflowError
from .sources import select_topic


def _placeholder_cover_bytes():
    """A plain solid-color PNG: a stand-in cover the human replaces at approval."""
    width, height, rgb = 900, 500, bytes((31, 58, 95))
    raw = b"".join(b"\x00" + rgb * width for _ in range(height))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))

# Per-provider reading specs for discovered topics. The spec id must equal the
# bridge's source_id stamp; allowed_domains must cover the URLs the provider
# actually returns (api.zhihu.com for TikHub, web hosts for Just One).
_SPEC_BASES = {
    ("tikhub", "zhihu"): {"url": "https://api.zhihu.com/",
                          "allowed_domains": ["api.zhihu.com"], "publisher": "知乎"},
    ("tikhub", "wechat"): {"url": "https://mp.weixin.qq.com/",
                           "allowed_domains": ["mp.weixin.qq.com"], "publisher": "微信公众号"},
    ("tikhub", "xiaohongshu"): {"url": "https://www.xiaohongshu.com/",
                                "allowed_domains": ["www.xiaohongshu.com"], "publisher": "小红书"},
    ("justoneapi", "zhihu"): {"url": "https://www.zhihu.com/",
                              "allowed_domains": ["www.zhihu.com", "zhuanlan.zhihu.com"],
                              "publisher": "知乎"},
    ("justoneapi", "wechat"): {"url": "https://mp.weixin.qq.com/",
                               "allowed_domains": ["mp.weixin.qq.com"], "publisher": "微信公众号"},
    ("justoneapi", "xiaohongshu"): {"url": "https://www.xiaohongshu.com/",
                                    "allowed_domains": ["www.xiaohongshu.com"],
                                    "publisher": "小红书"},
}


def discovery_spec(topic, category):
    """Build the collection source spec for one discovered topic, or None."""
    origin = topic.get("origin_id") or ""
    provider, _, source = origin.partition(":")
    base = _SPEC_BASES.get((provider, source))
    if base is None:
        return None
    return {**base, "id": origin.replace(":", "-"), "kind": "json",
            "fields": {"url": "url", "title": "title", "published_at": "published_at"},
            "origin_id": origin, "category": category, "primary": False,
            "enabled": True, "max_age_hours": 8760}


def read_original(topic, transport, *, now, allow_network=False, category="ai_tools"):
    """Read one discovered topic's original through the collection gates.

    Discovered topics carry a per-article source_id, while enrich_topic binds a
    topic to its feed-style source spec; the chain presents the provider spec
    as the reading source. The stored topic is never modified.
    """
    spec = discovery_spec(topic, category)
    if spec is None:
        raise WorkflowError("discovery_spec_unavailable")
    return enrich_topic({**topic, "source_id": spec["id"]}, spec, transport,
                        now=now, allow_network=allow_network)


def _candidates(work, report):
    """Pool topics imported from this report; the pool proposal leads if present."""
    urls = []
    for item in report.get("items") or []:
        if isinstance(item, dict) and item.get("url") and item["url"] not in urls:
            urls.append(item["url"])
    by_url = {}
    for row in work.store.db.execute("SELECT id, payload FROM wc_topics"):
        try:
            payload = json.loads(row[1])
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and payload.get("url") in urls:
            by_url[payload["url"]] = {"topic_id": row[0], **payload}
    ordered = [by_url[url] for url in urls if url in by_url]
    proposal = select_topic(work.store, work.cfg)
    if proposal and proposal.get("url") in by_url:
        chosen = by_url[proposal["url"]]
        ordered = [chosen] + [t for t in ordered if t is not chosen]
    return ordered


def run_chain(work, report, *, transport, allow_network=False, client=None,
              output_dir, cover_path=None, category="ai_tools", max_enrich_attempts=3):
    """Import a live discovery report, read one original, compose one draft.

    Composition requires exactly one cover asset. With no --cover supplied the
    chain writes a clearly-marked placeholder PNG into the output directory;
    the human replaces or confirms it at the approval step like any cover.
    """
    # A non-positive cap is never a real request: 0 would try nothing yet
    # report blocked_at_enrich, and a negative value would slice candidates
    # from the end. Reject before importing or writing anything.
    if type(max_enrich_attempts) is not int or max_enrich_attempts < 1:
        raise WorkflowError("invalid_max_attempts")
    # Validate the cover before importing anything: a missing or non-PNG
    # cover used to surface as a bare OSError after the topics were already
    # imported, leaving side effects behind a failed command. Error codes
    # match studio_flow._cover and article_sync's cover gate.
    if cover_path is not None:
        try:
            cover_bytes = Path(cover_path).read_bytes()
        except OSError:
            raise WorkflowError("cover_input_unreadable") from None
        if not cover_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise WorkflowError("cover_png_required")
        placeholder = False
    else:
        cover_bytes = _placeholder_cover_bytes()
        placeholder = True
    out = Path(output_dir)
    cover_file = out / "cover.png"
    try:
        out.mkdir(parents=True, exist_ok=True)
        cover_file.write_bytes(cover_bytes)
    except OSError:
        raise WorkflowError("cover_output_unwritable") from None
    imported = import_discovery_results(work.store, report, work.cfg, category=category)
    assets = [{"id": "chain-cover", "role": "cover", "scope": "wechat",
               "license": "self_created",
               "license_basis": "一键链路生成的占位封面，批准前由人工替换或确认"
               if placeholder else "用户在一键链路中提供的封面图",
               "owner": "景山川", "path": "cover.png",
               "sha256": hashlib.sha256(cover_bytes).hexdigest()}]
    cover = {"placeholder": placeholder, "path": str(cover_file)}
    attempts = []
    enriched = None
    for topic in _candidates(work, report)[:max_enrich_attempts]:
        try:
            evidence = read_original(topic, transport, now=work.clock(),
                                     allow_network=allow_network, category=category)
        except WorkflowError as error:
            attempts.append({"topic_id": topic["topic_id"], "stage": "enrich",
                             "error": error.code})
            continue
        enriched = (topic, evidence)
        break
    if enriched is None:
        return {"state": "blocked_at_enrich", "import": imported, "attempts": attempts,
                "cover": cover, "composed": False}
    topic, evidence = enriched
    try:
        generation = generate_topic(work, topic, [evidence], assets, str(out), str(out),
                                    client=client)
    except WorkflowError as error:
        return {"state": "blocked_at_compose", "import": imported, "attempts": attempts,
                "topic_id": topic["topic_id"], "evidence_url": evidence["url"],
                "cover": cover, "compose_error": error.code, "composed": False}
    return {"state": "composed" if generation.get("generation_state") == "prepared"
            else "compose_incomplete",
            "import": imported, "attempts": attempts, "topic_id": topic["topic_id"],
            "evidence": {"url": evidence["url"], "document_sha256": evidence["document_sha256"],
                         "simulation": evidence["simulation"]},
            "cover": cover,
            "generation": generation, "composed": generation.get("generation_state") == "prepared"}
