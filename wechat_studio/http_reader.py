"""One explicitly authorized public HTTPS GET with pinned DNS and bounded input.

Construction never resolves DNS or opens a connection. No proxy, credential,
cookie jar, redirect, decompressor, cache or retry implementation exists here.
``network_calls`` counts attempted HTTPS GETs; DNS lookups are counted separately.
Body reads recheck a monotonic deadline between single buffered reads. Header
parsing has stdlib line/count bounds and socket wait timeouts, not a strict
overall wall-clock deadline against a continuously trickling header stream.
"""

import http.client
import ipaddress
import logging
import math
from queue import Empty, Queue
import re
import socket
import ssl
from threading import Thread
import time
from urllib.parse import urlsplit

from .safety import WorkflowError, https_url


log = logging.getLogger(__name__)
SOURCE_READ_ERRORS = frozenset({
    "source_network_disabled", "source_allowlist_required", "invalid_reader_config",
    "invalid_source_url", "credential_like_input", "source_dns_failed", "source_dns_limit",
    "source_private_destination", "source_timeout", "source_tls_verification_failed",
    "source_tls_failed", "source_connection_failed", "source_http_failed", "source_read_failed",
    "source_redirect_refused", "source_auth_refused", "source_cookie_refused",
    "source_http_status", "source_headers_invalid", "source_compression_refused",
    "source_content_type", "source_encoding", "source_size_limit", "source_empty_response",
    "source_incomplete_response",
})
ALLOWED_MIME_TYPES = frozenset({
    "application/rss+xml", "application/atom+xml", "application/xml", "text/xml",
    "application/json", "application/feed+json", "text/html", "text/plain", "text/markdown",
})


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WorkflowError("source_timeout")
    return remaining


def _public_record(record):
    try:
        family, kind, protocol, _, address = record
        if family not in (socket.AF_INET, socket.AF_INET6) or kind != socket.SOCK_STREAM:
            return False
        if protocol not in (0, socket.IPPROTO_TCP) or address[1] != 443 or "%" in address[0]:
            return False
        ip = ipaddress.ip_address(address[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                or ip.is_loopback or ip.is_link_local):
            return False
        if isinstance(ip, ipaddress.IPv6Address):
            if (family != socket.AF_INET6 or len(address) != 4 or address[3] != 0
                    or ip.ipv4_mapped is not None or ip.teredo is not None or ip.sixtofour is not None
                    or ip in ipaddress.ip_network("64:ff9b::/96")
                    or ip in ipaddress.ip_network("64:ff9b:1::/48")):
                return False
        elif family != socket.AF_INET or len(address) != 2:
            return False
        return True
    except (TypeError, ValueError, IndexError):
        return False


def _resolve(host, deadline):
    # System DNS APIs have no per-call timeout. A daemon resolver lets the caller
    # stop at the deadline; a late answer can never initiate an HTTP connection.
    result = Queue(maxsize=1)

    def resolve():
        try:
            result.put((True, socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))
        except Exception:
            result.put((False, None))

    Thread(target=resolve, name="public-source-dns", daemon=True).start()
    try:
        success, addresses = result.get(timeout=_remaining(deadline))
    except Empty:
        raise WorkflowError("source_timeout") from None
    if not success:
        raise WorkflowError("source_dns_failed")
    if not isinstance(addresses, list) or not addresses or len(addresses) > 32:
        raise WorkflowError("source_dns_limit")
    if not all(_public_record(record) for record in addresses):
        raise WorkflowError("source_private_destination")
    return addresses


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, deadline):
        super().__init__(host, port=443, timeout=_remaining(deadline),
                         context=ssl.create_default_context())
        self.address, self.deadline = address, deadline
        self.network_socket = None

    def connect(self):
        if (self._tunnel_host or self.port != 443 or not self._context.check_hostname
                or self._context.verify_mode != ssl.CERT_REQUIRED):
            raise WorkflowError("source_tls_verification_failed")
        family, kind, protocol, _, target = self.address
        raw = socket.socket(family, kind, protocol)
        try:
            raw.settimeout(_remaining(self.deadline))
            raw.connect(target)
            raw.settimeout(_remaining(self.deadline))
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            self.network_socket = self.sock
        except BaseException:
            raw.close()
            raise


def _headers(response, max_bytes):
    values = {}
    for key, value in response.getheaders():
        if (not isinstance(key, str) or not isinstance(value, str)
                or re.search(r"[\x00-\x1f\x7f]", key + value)):
            raise WorkflowError("source_headers_invalid")
        values.setdefault(key.lower(), []).append(value.strip())
    for name in ("content-type", "content-length", "content-encoding", "transfer-encoding"):
        if len(values.get(name, [])) > 1:
            raise WorkflowError("source_headers_invalid")
    if values.get("set-cookie") or values.get("set-cookie2"):
        raise WorkflowError("source_cookie_refused")
    if values.get("www-authenticate") or values.get("proxy-authenticate"):
        raise WorkflowError("source_auth_refused")
    encoding = values.get("content-encoding", ["identity"])[0].lower()
    if encoding not in ("", "identity"):
        raise WorkflowError("source_compression_refused")
    transfer = values.get("transfer-encoding", [""])[0].lower()
    if transfer not in ("", "chunked") or transfer and "content-length" in values:
        raise WorkflowError("source_headers_invalid")
    length = values.get("content-length", [None])[0]
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,12}", length):
            raise WorkflowError("source_headers_invalid")
        length = int(length)
        if length > max_bytes:
            raise WorkflowError("source_size_limit")
    declared = values.get("content-type", [""])[0]
    parts = [part.strip() for part in declared.split(";")]
    mime = parts[0].lower()
    if mime not in ALLOWED_MIME_TYPES:
        raise WorkflowError("source_content_type")
    charsets = []
    for parameter in parts[1:]:
        key, separator, value = parameter.partition("=")
        if key.strip().lower() == "charset":
            if not separator:
                raise WorkflowError("source_encoding")
            charsets.append(value.strip().strip('"\'').lower())
    if len(charsets) > 1:
        raise WorkflowError("source_encoding")
    charset = charsets[0] if charsets else "utf-8"
    if charset not in ("utf-8", "utf8", "ascii", "us-ascii"):
        raise WorkflowError("source_encoding")
    return mime, "ascii" if charset in ("ascii", "us-ascii") else "utf-8-sig", length


class PublicHTTPSReader:
    simulation = False

    def __init__(self, allowed_domains, *, allow_network=False, timeout=10, max_bytes=1_000_000):
        if type(allow_network) is not bool:
            raise WorkflowError("invalid_reader_config")
        if (not isinstance(allowed_domains, (list, tuple)) or not allowed_domains
                or len(allowed_domains) > 100):
            raise WorkflowError("source_allowlist_required")
        for domain in allowed_domains:
            if not isinstance(domain, str):
                raise WorkflowError("invalid_reader_config")
            https_url("https://" + domain + "/", [domain])
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60
                or type(max_bytes) is not int or not 1 <= max_bytes <= 1_000_000):
            raise WorkflowError("invalid_reader_config")
        self.allowed_domains = tuple(domain.lower() for domain in allowed_domains)
        self.allow_network, self.timeout, self.max_bytes = allow_network, timeout, max_bytes
        self.request_count = 0
        self.dns_lookups = 0
        self.events = []
        self.calls = self.events

    @property
    def network_calls(self):
        return self.request_count

    def validate_url(self, url):
        if not isinstance(url, str) or len(url) > 4096:
            raise WorkflowError("invalid_source_url")
        https_url(url, self.allowed_domains)
        if urlsplit(url).fragment:
            raise WorkflowError("invalid_source_url")
        return url

    def _event(self, reason):
        self.events.append({"reason": reason, "request_count": self.request_count,
                            "dns_lookups": self.dns_lookups})
        log.info("public_source_read reason=%s request_count=%s dns_lookups=%s",
                 reason, self.request_count, self.dns_lookups)

    def read(self, url):
        connection = None
        response = None
        try:
            if self.allow_network is not True:
                raise WorkflowError("source_network_disabled")
            self.validate_url(url)
            parsed = urlsplit(url)
            deadline = time.monotonic() + self.timeout
            self.dns_lookups += 1
            addresses = _resolve(parsed.hostname, deadline)
            connection = _PinnedHTTPSConnection(parsed.hostname, addresses[0], deadline)
            self.request_count += 1
            connection.request("GET", (parsed.path or "/") + ("?" + parsed.query if parsed.query else ""),
                               headers={"User-Agent": "WechatContentStudio/0.1 public-source-reader",
                                        "Accept": ", ".join(sorted(ALLOWED_MIME_TYPES)),
                                        "Accept-Encoding": "identity", "Connection": "close"})
            if connection.network_socket is not None:
                connection.network_socket.settimeout(_remaining(deadline))
            response = connection.getresponse()
            _remaining(deadline)
            if 300 <= response.status < 400:
                raise WorkflowError("source_redirect_refused")
            if response.status in (401, 403, 407):
                raise WorkflowError("source_auth_refused")
            if response.status != 200:
                raise WorkflowError("source_http_status")
            mime, encoding, length = _headers(response, self.max_bytes)
            chunks, size = [], 0
            while True:
                remaining = _remaining(deadline)
                if connection.network_socket is not None:
                    connection.network_socket.settimeout(remaining)
                chunk = response.read1(min(65_536, self.max_bytes + 1 - size))
                _remaining(deadline)
                if not isinstance(chunk, bytes):
                    raise WorkflowError("source_read_failed")
                if not chunk:
                    break
                size += len(chunk)
                if size > self.max_bytes:
                    raise WorkflowError("source_size_limit")
                chunks.append(chunk)
            if length is not None and size != length:
                raise WorkflowError("source_incomplete_response")
            body = b"".join(chunks)
            if not body:
                raise WorkflowError("source_empty_response")
            try:
                body.decode(encoding)
            except UnicodeError:
                raise WorkflowError("source_encoding") from None
            self._event("read_ok")
            return {"body": body, "content_type": mime + "; charset=utf-8"}
        except WorkflowError as error:
            self._event(error.code if error.code in SOURCE_READ_ERRORS else "source_read_failed")
            raise
        except ssl.SSLCertVerificationError:
            code = "source_tls_verification_failed"
        except ssl.SSLError:
            code = "source_tls_failed"
        except (TimeoutError, socket.timeout):
            code = "source_timeout"
        except http.client.IncompleteRead:
            code = "source_incomplete_response"
        except http.client.HTTPException:
            code = "source_http_failed"
        except OSError:
            code = "source_connection_failed"
        except Exception:
            code = "source_read_failed"
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
        self._event(code)
        raise WorkflowError(code) from None
