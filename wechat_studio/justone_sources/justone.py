"""Just One API first-page search. No retries, pagination, publishing or scheduler."""
from __future__ import annotations

import json
import math
import re
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, quote_plus, urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .normalize import normalize

BASE_URL = "https://api.justoneapi.com"
SOURCES = ("wechat", "zhihu", "xiaohongshu")
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
ERROR_CODES = {
    100: "invalid_token", 301: "collection_failed", 302: "rate_limited",
    303: "daily_quota_exceeded", 400: "invalid_parameters", 500: "provider_error",
    600: "permission_denied", 601: "insufficient_balance", 602: "token_spend_limit",
}


def search_plan(keyword: str, sources: tuple[str, ...] = SOURCES,
                sort: str = "relevance", period: str = "all") -> list[dict[str, Any]]:
    if not isinstance(keyword, str) or not 1 <= len(keyword.strip()) <= 200:
        raise ValueError("keyword must contain 1-200 characters")
    if not sources or any(s not in SOURCES for s in sources):
        raise ValueError("sources must contain wechat, zhihu or xiaohongshu")
    if sort not in ("relevance", "latest", "hot"):
        raise ValueError("unsupported sort")
    if period not in ("all", "day", "week", "half_year"):
        raise ValueError("unsupported period")
    plans = []
    for source in dict.fromkeys(sources):
        fields: dict[str, Any] = {"keyword": keyword.strip()}
        if source == "wechat":
            method, path = "POST", "/api/weixin/search-article/v1"
            fields.update(currentPage=1, offset=0, cookies_buffer="",
                          sortType={"relevance": "COMPREHENSIVE", "latest": "LATEST", "hot": "HOT"}[sort],
                          publishTimeType={"all": "ALL", "day": "ONE_DAY", "week": "SEVEN_DAYS", "half_year": "HALF_YEAR"}[period])
        elif source == "zhihu":
            method, path = "GET", "/api/zhihu/search/v1"
            fields.update(offset=0, showAllTopics="FALSE")
            if sort != "relevance":
                fields["sort"] = {"latest": "created_time", "hot": "upvoted_count"}[sort]
            if period != "all":
                fields["timeInterval"] = {"day": "a_day", "week": "a_week", "half_year": "half_a_year"}[period]
        else:
            method, path = "GET", "/api/xiaohongshu/search-note/v4"
            fields.update(page=1, noteType="ALL",
                          sortType={"relevance": "general", "latest": "time_descending", "hot": "popularity_descending"}[sort],
                          timeFilter={"all": "ALL", "day": "ONE_DAY", "week": "ONE_WEEK", "half_year": "HALF_YEAR"}[period])
        plans.append({"source": source, "method": method, "path": path, "fields": fields})
    return plans


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward the API token to a redirect destination.


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    content_type: str = "application/json"


Transport = Callable[[Request, float], HttpResponse]


def _http(request: Request, timeout: float) -> HttpResponse:
    # A separate opener per worker; TLS verification remains enabled.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    context.keylog_filename = None
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context, debuglevel=0), _NoRedirect())
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as error:
        response = error  # Read structured errors without logging their token-bearing URL.
    with response:
        return HttpResponse(response.code, response.read(MAX_RESPONSE_BYTES + 1),
                            response.headers.get("Content-Type", ""))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _redact(value: Any, token: str) -> Any:
    secrets = {token, quote(token, safe=""), quote_plus(token), quote(quote(token, safe=""), safe="")}
    secrets.discard("")
    sensitive = re.compile(r"token|secret|password|authorization|cookie|api[_-]?key", re.I)

    def clean(obj: Any, depth: int = 0) -> Any:
        if depth > 30:
            return "[TRUNCATED]"
        if isinstance(obj, dict):
            return {clean(str(k), depth + 1): ("[REDACTED]" if sensitive.search(str(k)) else clean(v, depth + 1))
                    for k, v in obj.items()}
        if isinstance(obj, list):
            return [clean(v, depth + 1) for v in obj]
        if isinstance(obj, str):
            for secret in sorted(secrets, key=len, reverse=True):
                obj = obj.replace(secret, "[REDACTED]")
            return re.sub(r"(?i)([?&](?:token|access_token|xsec_token|api_key)=)[^&#\s\"']*", r"\1[REDACTED]", obj)
        return obj
    return clean(value)


class JustOneClient:
    def __init__(self, token: str = "", *, allow_billable: bool = False,
                 timeout: float = 120, max_requests: int = 3,
                 transport: Transport | None = None):
        if not isinstance(token, str):
            raise ValueError("token must be a string")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 300:
            raise ValueError("timeout must be between 1 and 300 seconds")
        if type(max_requests) is not int or not 1 <= max_requests <= 100:
            raise ValueError("max_requests must be between 1 and 100")
        self._token = token.strip()
        self._allowed = allow_billable is True
        self._timeout = float(timeout)
        self._limit = max_requests
        self._used = 0
        self._lock = threading.Lock()
        self._transport = transport or _http

    def search(self, keyword: str, *, sources: tuple[str, ...] = SOURCES,
               sort: str = "relevance", period: str = "all",
               include_raw: bool = False) -> dict[str, Any]:
        plans = search_plan(keyword, sources, sort, period)
        if not self._allowed:
            raise ValueError("live calls require explicit allow_billable=True")
        if not self._token or self._token.lower() in {"your_api_key", "your_token", "replace_me"}:
            raise ValueError("set JUSTONEAPI_TOKEN or use --prompt-token")
        # Reserve the WHOLE batch before starting any request; lifetime cap per client.
        with self._lock:
            if self._used + len(plans) > self._limit:
                raise ValueError("request budget exceeded; no requests were sent for this batch")
            self._used += len(plans)
            reserved = self._used
        with ThreadPoolExecutor(max_workers=len(plans)) as pool:
            results = list(pool.map(lambda p: self._search_one(p, include_raw), plans))
        report = {
            "mode": "live", "provider": "justoneapi", "keyword": keyword.strip(),
            "ingestion_status": "discovery_only", "potentially_billable": True,
            "actual_cost": None,
            "requests_reserved": len(plans), "client_requests_reserved": reserved,
            "max_requests": self._limit, "automatic_retries": 0,
            "ok": all(r["ok"] and r["normalization"]["status"] not in ("partial", "unrecognized") for r in results),
            "results": results,
            "items": [item for result in results for item in result.get("normalization", {}).get("items", [])],
        }
        return _redact(report, self._token)

    def _search_one(self, plan: dict[str, Any], include_raw: bool) -> dict[str, Any]:
        base = {"source": plan["source"], "endpoint": plan["path"],
                "fetched_at": datetime.now(timezone.utc).isoformat()}

        def fail(kind: str, **details: Any) -> dict[str, Any]:
            return {**base, "ok": False, "error": {"kind": kind, **details}}

        fields = {**plan["fields"], "token": self._token}
        encoded = urlencode(fields).encode("utf-8")
        url = BASE_URL + plan["path"]
        headers = {"Accept": "application/json", "User-Agent": "wechat-content-studio/0.1"}
        body = None
        if plan["method"] == "POST":
            body = encoded
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            url += "?" + encoded.decode("ascii")
        request = Request(url, data=body, headers=headers, method=plan["method"])
        try:
            response = self._transport(request, self._timeout)
            if len(response.body) > MAX_RESPONSE_BYTES:
                return fail("response_too_large")
            is_json = "json" in response.content_type.lower()
            if not is_json:
                return fail("http_error" if not 200 <= response.status < 300 else "non_json_response",
                            http_status=response.status)
            try:
                payload = json.loads(response.body, object_pairs_hook=_unique_object)
            except (ValueError, UnicodeError, RecursionError):
                return fail("invalid_json", http_status=response.status)
            if not isinstance(payload, dict) or type(payload.get("code")) is not int:
                return fail("invalid_envelope", http_status=response.status)
            code = payload["code"]
            if code != 0:
                return fail(ERROR_CODES.get(code, "unknown_business_error"),
                            business_code=code, http_status=response.status)
            if not 200 <= response.status < 300:
                return fail("http_error", http_status=response.status)
            clean_data = _redact(payload.get("data"), self._token)
            result = {**base, "ok": True, "http_status": response.status,
                      "normalization": normalize(plan["source"], clean_data, base["fetched_at"])}
            if include_raw:
                result["provider_data"] = clean_data
            return result
        except (TimeoutError, URLError, OSError):
            # Exception text may contain the full request URL. Never return it.
            return fail("network_or_timeout", retry_performed=False)
        except Exception:
            # One failed platform must not discard the other two platform results.
            return fail("unexpected_response_or_transport", retry_performed=False)
