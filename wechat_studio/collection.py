"""Bounded RSS/Atom/JSON collection with separate public-read authorization.

Feeds discover candidates. Neither a successful read nor a primary feed turns a
summary into verified evidence. Public HTTPS reads use the dedicated safe reader.
"""

import copy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from html.parser import HTMLParser
from importlib.resources import files
import json
from pathlib import PurePosixPath
import re
from urllib.parse import urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
from xml.parsers import expat

from .safety import WorkflowError, aware_time, canonical, fingerprint, https_url, safe_id, screen_secrets
from .http_reader import PublicHTTPSReader, SOURCE_READ_ERRORS
from .sources import collect_snapshot

MAX_BODY_BYTES = 1_000_000
MAX_SOURCES = 20
MAX_ITEMS = 50
MAX_TOTAL_ITEMS = 200
_REQUIRED = {"id", "kind", "url", "allowed_domains", "publisher", "origin_id", "primary",
             "category", "enabled", "max_age_hours"}
_OPTIONAL = {"fields", "items_path", "original_group"}
_FIELD_KEYS = {"url", "title", "summary", "published_at", "original_group", "original_url"}
_FAILURES = {
    "invalid_source_spec", "invalid_source_url", "credential_like_input", "invalid_id",
    "mock_source_read_failed", "invalid_mock_response", "source_size_limit", "source_encoding",
    "source_content_type", "xml_declarations_blocked", "xml_structure_limit", "invalid_xml",
    "unexpected_xml_document", "invalid_json_feed", "invalid_json_path", "invalid_feed_item",
    "source_rejected",
} | SOURCE_READ_ERRORS


class MockSourceTransport:
    """Exact fixture lookups; no fallback, redirects, login or external IO."""

    simulation = True

    def __init__(self, responses):
        if not isinstance(responses, dict):
            raise WorkflowError("invalid_mock_response")
        self.responses = copy.deepcopy(responses)
        self.calls = []

    def read(self, url):
        self.calls.append(url)
        if url not in self.responses:
            raise WorkflowError("mock_source_read_failed")
        return copy.deepcopy(self.responses[url])


def _transport(transport, *, allow_network=False, cfg=None):
    if type(transport) is MockSourceTransport and transport.simulation is True:
        return True
    if type(transport) is PublicHTTPSReader and transport.simulation is False:
        if (allow_network is not True or transport.allow_network is not True
                or cfg is not None and cfg.get("source_network_enabled") is not True):
            raise WorkflowError("source_network_disabled")
        if cfg is not None and not cfg.get("source_allowed_domains"):
            raise WorkflowError("source_allowlist_required")
        return False
    raise WorkflowError("simulated_transport_required")


def _global_url(url, transport, cfg=None):
    if type(transport) is PublicHTTPSReader:
        if cfg is not None:
            https_url(url, cfg.get("source_allowed_domains"))
        transport.validate_url(url)


def _now(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise WorkflowError("collection_time_required")
    return value.astimezone(timezone.utc)


def _text(value, maximum, *, required=False):
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise WorkflowError("invalid_feed_item")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value):
        raise WorkflowError("invalid_feed_item")
    screen_secrets(value)
    return value.strip()


def _spec(value, categories=None):
    if (not isinstance(value, dict) or not _REQUIRED <= value.keys()
            or set(value) - _REQUIRED - _OPTIONAL):
        raise WorkflowError("invalid_source_spec")
    screen_secrets(value)
    safe_id(value["id"])
    if value["kind"] not in ("rss", "atom", "json"):
        raise WorkflowError("invalid_source_spec")
    domains = value["allowed_domains"]
    if not isinstance(domains, list) or not domains or len(domains) > 20:
        raise WorkflowError("invalid_source_spec")
    https_url(value["url"], domains)
    if len(value["url"]) > 4096:
        raise WorkflowError("invalid_source_spec")
    for key in ("publisher", "origin_id", "category"):
        _text(value[key], 200, required=True)
    if categories is not None and value["category"] not in categories:
        raise WorkflowError("invalid_source_spec")
    if type(value["primary"]) is not bool or type(value["enabled"]) is not bool:
        raise WorkflowError("invalid_source_spec")
    if type(value["max_age_hours"]) is not int or not 1 <= value["max_age_hours"] <= 8760:
        raise WorkflowError("invalid_source_spec")
    if "original_group" in value:
        _text(value["original_group"], 200, required=True)
    if value["kind"] == "json":
        mapping = value.get("fields")
        if (not isinstance(mapping, dict) or not {"url", "title", "published_at"} <= mapping.keys()
                or set(mapping) - _FIELD_KEYS):
            raise WorkflowError("invalid_source_spec")
        for path in mapping.values():
            _path_parts(path)
        if "items_path" in value:
            _path_parts(value["items_path"])
    elif "fields" in value or "items_path" in value:
        raise WorkflowError("invalid_source_spec")
    return value


def _path_parts(path):
    if (not isinstance(path, str) or len(path) > 200 or not re.fullmatch(
            r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", path)):
        raise WorkflowError("invalid_json_path")
    return path.split(".")


def _path(data, path):
    for part in _path_parts(path):
        if not isinstance(data, dict) or part not in data:
            raise WorkflowError("invalid_feed_item")
        data = data[part]
    return data


def _read(transport, url):
    try:
        response = transport.read(url)
    except WorkflowError as error:
        if type(transport) is PublicHTTPSReader and error.code in SOURCE_READ_ERRORS:
            raise
        raise WorkflowError("mock_source_read_failed") from None
    except Exception:
        raise WorkflowError("mock_source_read_failed") from None
    if (not isinstance(response, dict) or set(response) != {"body", "content_type"}
            or not isinstance(response["body"], bytes) or not isinstance(response["content_type"], str)):
        raise WorkflowError("invalid_mock_response")
    body = response["body"]
    if not body or len(body) > MAX_BODY_BYTES:
        raise WorkflowError("source_size_limit")
    try:
        text = body.decode("utf-8-sig")
    except UnicodeError:
        raise WorkflowError("source_encoding") from None
    screen_secrets(text)
    return body, text, response["content_type"].split(";", 1)[0].strip().lower()


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "svg", "noscript", "iframe", "object", "embed"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg", "noscript", "iframe", "object", "embed"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, value):
        if not self.hidden and value.strip():
            self.parts.append(value.strip())


def _plain(value, maximum):
    _text(value, maximum)
    parser = _PlainText()
    parser.feed(value)
    return " ".join(parser.parts)


def _xml(text):
    parser = expat.ParserCreate()
    depth, count = 0, 0

    def blocked(*args):
        raise WorkflowError("xml_declarations_blocked")

    def start(*args):
        nonlocal depth, count
        depth += 1
        count += 1
        if depth > 64 or count > 10_000:
            raise WorkflowError("xml_structure_limit")

    def end(*args):
        nonlocal depth
        depth -= 1

    parser.StartDoctypeDeclHandler = blocked
    parser.EntityDeclHandler = blocked
    parser.ExternalEntityRefHandler = blocked
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(text, True)
        return ET.fromstring(text)
    except WorkflowError:
        raise
    except (expat.ExpatError, ET.ParseError, ValueError):
        raise WorkflowError("invalid_xml") from None


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def _entries(text, kind):
    root = _xml(text)
    expected = {"feed"} if kind == "atom" else {"rss", "rdf"}
    if _local(root.tag) not in expected:
        raise WorkflowError("unexpected_xml_document")
    tag = "entry" if kind == "atom" else "item"
    entries = [entry for entry in root.iter() if _local(entry.tag) == tag]
    output = []
    for entry in entries[:MAX_ITEMS]:
        value = {}
        for child in entry:
            name = _local(child.tag)
            text_value = "".join(child.itertext()).strip()
            if name == "link":
                if child.get("href") and child.get("rel", "alternate") == "alternate":
                    value.setdefault("url", child.get("href"))
                elif not child.get("href") and text_value:
                    value.setdefault("url", text_value)
            elif name == "title":
                value["title"] = text_value
            elif name in ("pubdate", "published", "date"):
                value["published_at"] = text_value
            elif name == "updated":
                value.setdefault("published_at", text_value)
            elif name in ("description", "summary", "content", "encoded"):
                value.setdefault("summary", text_value)
        output.append(value)
    return output, max(0, len(entries) - MAX_ITEMS)


def _json_entries(text, spec):
    def invalid_constant(value):
        raise ValueError()

    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    try:
        data = json.loads(text, parse_constant=invalid_constant, object_pairs_hook=unique_pairs)
        screen_secrets(data)
        entries = _path(data, spec["items_path"]) if spec.get("items_path") else data
        if not isinstance(entries, list):
            raise ValueError()
    except (ValueError, TypeError, RecursionError):
        raise WorkflowError("invalid_json_feed") from None
    output = []
    for entry in entries[:MAX_ITEMS]:
        try:
            mapped = {key: _path(entry, path) for key, path in spec["fields"].items()}
        except WorkflowError:
            mapped = {}
        output.append(mapped)
    return output, max(0, len(entries) - MAX_ITEMS)


def _url(value, spec):
    if (not isinstance(value, str) or not value.strip() or len(value) > 4096
            or re.search(r"[\x00-\x20\x7f\\]", value)):
        raise WorkflowError("invalid_source_url")
    url = urljoin(spec["url"], value)
    https_url(url, spec["allowed_domains"])
    parts = urlsplit(url)
    host = parts.hostname.lower()
    return urlunsplit(("https", "[" + host + "]" if ":" in host else host,
                       parts.path or "/", parts.query, ""))


def _published(value):
    if not isinstance(value, str) or len(value) > 100:
        raise WorkflowError("invalid_feed_item")
    try:
        date = aware_time(value)
    except WorkflowError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            raise WorkflowError("invalid_feed_item") from None
    return date.astimezone(timezone.utc)


def _candidate(item, spec, now, document_sha, *, simulation=True):
    published = _published(item.get("published_at"))
    age = (now - published).total_seconds()
    if age < 0 or age > spec["max_age_hours"] * 3600:
        raise WorkflowError("invalid_feed_item")
    discovered = _url(item.get("url"), spec)
    original = _url(item["original_url"], spec) if "original_url" in item else discovered
    group = item.get("original_group", spec.get("original_group", spec["origin_id"]))
    _text(group, 200, required=True)
    title = _plain(_text(item.get("title"), 500, required=True), 500)
    if not title:
        raise WorkflowError("invalid_feed_item")
    return {"url": original, "title": title, "summary": _plain(item.get("summary", ""), 10_000),
            "published_at": published.isoformat(), "publisher": spec["publisher"],
            "category": spec["category"], "source_id": spec["id"], "feed_url": spec["url"],
            "feed_item_url": discovered, "origin_id": spec["origin_id"], "original_group": group,
            "primary": spec["primary"], "retrieved_at": now.isoformat(), "simulation": simulation,
            "verified": False, "document_sha256": document_sha,
            "evidence_status": "needs_original_document"}


def collect_sources(store, source_specs, transport, cfg, *, now, allow_network=False):
    """Isolated per-source parsing and import, with a local platform-only dedup scope."""
    if not isinstance(cfg, dict):
        raise WorkflowError("invalid_collection_request")
    simulation = _transport(transport, allow_network=allow_network, cfg=cfg)
    now = _now(now)
    if (not isinstance(source_specs, list) or len(source_specs) > MAX_SOURCES
            or not isinstance(cfg, dict) or cfg.get("mode", "mock") != "mock"):
        raise WorkflowError("invalid_collection_request")
    before_calls = 0 if simulation else transport.network_calls
    before_dns = 0 if simulation else transport.dns_lookups
    report = {"simulation": simulation, "imported": 0, "duplicates": 0, "rejected_items": 0,
              "sources": [], "consumption_state_shared": False, "network_calls": 0,
              "dns_lookups": 0, "network_call_basis": "http_get_attempts"}
    seen_sources, seen_urls = set(), set()
    for index, supplied in enumerate(source_specs):
        sid = "source-" + str(index + 1)
        if isinstance(supplied, dict):
            try:
                sid = safe_id(supplied.get("id"))
            except WorkflowError:
                pass
        result = {"id": sid, "status": "failed", "imported": 0, "duplicates": 0,
                  "rejected_items": 0, "truncated_items": 0}
        source_calls = 0 if simulation else transport.network_calls
        source_dns = 0 if simulation else transport.dns_lookups
        try:
            spec = _spec(supplied, cfg.get("categories", {}))
            if spec["id"] in seen_sources:
                raise WorkflowError("invalid_source_spec")
            seen_sources.add(spec["id"])
            if not spec["enabled"]:
                result.update(status="disabled")
            elif len(seen_urls) >= MAX_TOTAL_ITEMS:
                result.update(status="skipped", reason="collection_item_limit")
            else:
                _global_url(spec["url"], transport, cfg)
                body, text, mime = _read(transport, spec["url"])
                if spec["kind"] == "json":
                    if mime not in ("application/json", "application/feed+json"):
                        raise WorkflowError("source_content_type")
                    entries, truncated = _json_entries(text, spec)
                else:
                    if mime not in ("application/xml", "text/xml", "application/rss+xml",
                                    "application/atom+xml"):
                        raise WorkflowError("source_content_type")
                    entries, truncated = _entries(text, spec["kind"])
                accepted = []
                observed = []
                batch_urls = set()
                document_sha = hashlib.sha256(body).hexdigest()
                for item in entries:
                    try:
                        candidate = _candidate(item, spec, now, document_sha,
                                               simulation=simulation)
                        _global_url(candidate["url"], transport, cfg)
                        _global_url(candidate["feed_item_url"], transport, cfg)
                    except (WorkflowError, TypeError, ValueError):
                        result["rejected_items"] += 1
                        continue
                    observed.append(candidate)
                    if candidate["url"] in seen_urls or candidate["url"] in batch_urls:
                        result["duplicates"] += 1
                        continue
                    if len(seen_urls) + len(batch_urls) >= MAX_TOTAL_ITEMS:
                        truncated += 1
                        continue
                    batch_urls.add(candidate["url"])
                    accepted.append(candidate)
                saved = collect_snapshot(store, accepted, cfg)
                seen_urls.update(batch_urls)
                result.update(status="collected", imported=saved["imported"],
                              truncated_items=truncated, provenance=[{
                                  k: item[k] for k in ("url", "source_id", "feed_url", "origin_id",
                                                      "original_group", "primary", "published_at",
                                                      "retrieved_at", "verified", "document_sha256")
                              } for item in observed])
                result["duplicates"] += len(accepted) - saved["imported"]
        except WorkflowError as error:
            result["reason"] = error.code if error.code in _FAILURES else "source_rejected"
        except Exception:
            result["reason"] = "source_rejected"
        result["network_calls"] = 0 if simulation else transport.network_calls - source_calls
        result["dns_lookups"] = 0 if simulation else transport.dns_lookups - source_dns
        report["sources"].append(result)
        for key in ("imported", "duplicates", "rejected_items"):
            report[key] += result[key]
    report["network_calls"] = 0 if simulation else transport.network_calls - before_calls
    report["dns_lookups"] = 0 if simulation else transport.dns_lookups - before_dns
    return report


def enrich_topic(topic, source_spec, transport, *, now, allow_network=False):
    """Read original public data or a fixture; retrieval never grants verification."""
    simulation = _transport(transport, allow_network=allow_network)
    now = _now(now)
    spec = _spec(source_spec)
    if not spec["enabled"] or not isinstance(topic, dict):
        raise WorkflowError("invalid_enrichment_request")
    screen_secrets(topic)
    if topic.get("source_id") not in (None, spec["id"]):
        raise WorkflowError("topic_source_mismatch")
    url = _url(topic.get("url"), spec)
    _global_url(spec["url"], transport)
    _global_url(url, transport)
    before_calls = 0 if simulation else transport.network_calls
    before_dns = 0 if simulation else transport.dns_lookups
    body, text, mime = _read(transport, url)
    if mime == "text/html":
        text = _plain(text, MAX_BODY_BYTES)
    elif mime == "application/json":
        try:
            value = json.loads(text)
            screen_secrets(value)
            text = canonical(value)
        except (ValueError, RecursionError):
            raise WorkflowError("original_document_invalid") from None
    elif mime not in ("text/plain", "text/markdown"):
        raise WorkflowError("original_document_required")
    if not text.strip():
        raise WorkflowError("original_document_required")
    group = topic.get("original_group", spec.get("original_group", spec["origin_id"]))
    _text(group, 200, required=True)
    return {"id": spec["id"][:80] + "-" + fingerprint(url)[:12], "url": url,
            "title": _text(topic.get("title"), 500, required=True), "publisher": spec["publisher"],
            "origin_id": spec["origin_id"], "original_group": group, "primary": spec["primary"],
            "kind": "primary_document" if spec["primary"] else "retrieved_document",
            "source_id": spec["id"], "feed_url": spec["url"], "retrieved_at": now.isoformat(),
            "published_at": None, "feed_published_at": topic.get("published_at"),
            "excerpt": text[:30_000], "excerpt_truncated": len(text) > 30_000,
            "document_sha256": hashlib.sha256(body).hexdigest(), "verified": False,
            "simulation": simulation,
            "network_calls": 0 if simulation else transport.network_calls - before_calls,
            "dns_lookups": 0 if simulation else transport.dns_lookups - before_dns,
            "verification_note": ("mock_retrieval_only_requires_human_fact_and_attribution_check"
                                  if simulation else
                                  "public_retrieval_only_requires_human_fact_and_attribution_check")}


def _resource(name):
    return files("wechat_studio").joinpath("resources", "collection", name)


def load_fixture_sources():
    return json.loads(_resource("sources.json").read_text(encoding="utf-8"))


def fixture_transport():
    manifest = json.loads(_resource("manifest.json").read_text(encoding="utf-8"))
    responses = {}
    for url, value in manifest.items():
        path = PurePosixPath(value["path"])
        if path.is_absolute() or ".." in path.parts:
            raise WorkflowError("invalid_fixture_path")
        responses[url] = {"body": _resource(str(path)).read_bytes(),
                          "content_type": value["content_type"]}
    return MockSourceTransport(responses)
