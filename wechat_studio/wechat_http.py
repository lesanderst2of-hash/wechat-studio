"""Opt-in, draft-only HTTPS transport; construction and default calls perform no I/O.

The protocol shapes enforced here were verified against the official
documentation on 2026-10-25 (see docs/wechat-contract-verification.md); this
layer is not an account permission claim.
Only api.weixin.qq.com:443 and the seven reviewed draft/media/token routes exist.
No environment proxy, redirects, cookie jar, decompression, retries, credential
loading, publication or mass-send is implemented. Tests use memory sockets only.
"""

import http.client
import io
import json as jsonlib
import math
import re
import socket
import ssl
import sys
import time
from urllib.parse import urlencode

from .adapter import CapabilityUnconfirmed, InvalidPayload, ResultUnknown
from .editorial import _validate_png
from .http_reader import _remaining, _resolve
from .safety import WorkflowError


_HOST = "api.weixin.qq.com"
_TOKEN = "/cgi-bin/stable_token"
_COVER = "/cgi-bin/material/add_material"
_INLINE = "/cgi-bin/media/uploadimg"
_ROUTES = frozenset({_TOKEN, _COVER, _INLINE, "/cgi-bin/draft/add",
                     "/cgi-bin/draft/update", "/cgi-bin/draft/get",
                     "/cgi-bin/draft/batchget"})
_MAX_JSON = 500_000
_MAX_MEDIA = 5_001_000
_MAX_HEADERS = 32_768


def _verified_context():
    """Preserve verified client defaults without inheriting TLS key logging.

    ssl.create_default_context() honors SSLKEYLOGFILE and may create its file
    immediately. Construct the client context explicitly so no keylog path is
    consulted or touched. Do not edit the host environment or shared SSL defaults.
    The verification flags mirror CPython's 3.13+ default-context additions.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    if sys.version_info >= (3, 13):
        context.verify_flags |= (getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
                                 | getattr(ssl, "VERIFY_X509_STRICT", 0))
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    # PROTOCOL_TLS_CLIENT leaves minimum_version at MINIMUM_SUPPORTED on this
    # runtime. Pin the floor explicitly; do not call create_default_context,
    # which would honor SSLKEYLOGFILE.
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if getattr(context, "keylog_filename", None) not in (None, ""):
        raise CapabilityUnconfirmed()
    return context


def _text(value, maximum):
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and all(32 < ord(char) < 127 for char in value))


def _json_bytes(value):
    def visit(item, depth=0):
        if depth > 16:
            raise InvalidPayload()
        if isinstance(item, dict):
            if len(item) > 1_000 or any(not isinstance(key, str) for key in item):
                raise InvalidPayload()
            for key, child in item.items():
                if len(key) > 1_000:
                    raise InvalidPayload()
                visit(child, depth + 1)
        elif isinstance(item, list):
            if len(item) > 1_000:
                raise InvalidPayload()
            for child in item:
                visit(child, depth + 1)
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise InvalidPayload()
        elif item is not None and type(item) not in (str, bool, int):
            raise InvalidPayload()
    if not isinstance(value, dict):
        raise InvalidPayload()
    try:
        visit(value)
        data = jsonlib.dumps(value, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
        raise InvalidPayload() from None
    if len(data) > _MAX_JSON:
        raise InvalidPayload()
    return data


def _boundary(headers):
    if not isinstance(headers, dict) or set(headers) != {"Content-Type"}:
        raise InvalidPayload()
    value = headers["Content-Type"]
    if not isinstance(value, str):
        raise InvalidPayload()
    match = re.fullmatch(r"multipart/form-data; boundary=(wechat-studio-[a-f0-9]{24})", value)
    if match is None:
        raise InvalidPayload()
    return match[1], value


def _jpeg_bytes(body, headers):
    if not isinstance(body, bytes) or not 1 <= len(body) <= _MAX_MEDIA:
        raise InvalidPayload()
    boundary, _value = _boundary(headers)
    prefix = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
              'filename="image.jpg"\r\nContent-Type: image/jpeg\r\n\r\n').encode()
    suffix = ("\r\n--" + boundary + "--\r\n").encode()
    if not body.startswith(prefix) or not body.endswith(suffix):
        raise InvalidPayload()
    image = body[len(prefix):-len(suffix)]
    if (len(image) >= 1_000_000 or not image.startswith(b"\xff\xd8\xff")
            or not image.endswith(b"\xff\xd9")):
        raise InvalidPayload()
    if ("\r\n--" + boundary).encode() in image:
        raise InvalidPayload()
    return image


def _video_parts(body, headers):
    if not isinstance(body, bytes) or not 1 <= len(body) <= 10_200_000:
        raise InvalidPayload()
    boundary, _value = _boundary(headers)
    head = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
            'filename="video.mp4"\r\nContent-Type: video/mp4\r\n\r\n').encode()
    middle = ("\r\n--" + boundary + '\r\nContent-Disposition: form-data; name="description"\r\n'
              "Content-Type: application/json\r\n\r\n").encode()
    suffix = ("\r\n--" + boundary + "--\r\n").encode()
    if not body.startswith(head) or not body.endswith(suffix) or middle not in body:
        raise InvalidPayload()
    rest = body[len(head):-len(suffix)]
    video, desc = rest.split(middle, 1)
    if len(video) > 10_000_000 or not video or b"ftyp" not in video[:64]:
        raise InvalidPayload()
    if ("\r\n--" + boundary).encode() in video:
        raise InvalidPayload()
    try:
        parsed = jsonlib.loads(desc.decode("utf-8"))
    except (UnicodeError, jsonlib.JSONDecodeError):
        raise InvalidPayload() from None
    if (not isinstance(parsed, dict) or set(parsed) != {"title", "introduction"}
            or not isinstance(parsed["title"], str) or not parsed["title"].strip()
            or not isinstance(parsed["introduction"], str) or not parsed["introduction"].strip()
            or len(parsed["title"]) > 64 or len(parsed["introduction"]) > 120
            or any(ord(char) < 32 for char in parsed["title"] + parsed["introduction"])):
        raise InvalidPayload()
    expected = jsonlib.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if desc != expected:
        raise InvalidPayload()
    return video, parsed


def _multipart(body, headers, max_image_bytes=5_000_000):
    if (not isinstance(body, bytes) or not 1 <= len(body) <= _MAX_MEDIA
            or not isinstance(headers, dict) or set(headers) != {"Content-Type"}):
        raise InvalidPayload()
    boundary, value = _boundary(headers)
    prefix = ("--" + boundary + '\r\nContent-Disposition: form-data; name="media"; '
              'filename="image.png"\r\nContent-Type: image/png\r\n\r\n').encode()
    suffix = ("\r\n--" + boundary + "--\r\n").encode()
    if not body.startswith(prefix) or not body.endswith(suffix):
        raise InvalidPayload()
    image = body[len(prefix):-len(suffix)]
    if len(image) > max_image_bytes or not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise InvalidPayload()
    # A second MIME part, or a boundary embedded in image data, is never sent.
    if ("\r\n--" + boundary).encode() in image:
        raise InvalidPayload()
    try:
        _validate_png(image)
    except WorkflowError:
        raise InvalidPayload() from None
    return body, value


def _request(method, path, query, document, body, headers):
    if method != "POST" or not isinstance(path, str) or path not in _ROUTES:
        raise InvalidPayload()
    if path == _TOKEN:
        if query not in (None, {}) or headers not in (None, {}):
            raise InvalidPayload()
        if (not isinstance(document, dict) or set(document) != {
                "grant_type", "appid", "secret", "force_refresh"}
                or document["grant_type"] != "client_credential"
                or not _text(document["appid"], 128) or not _text(document["secret"], 256)
                or document["force_refresh"] is not False or body is not None):
            raise InvalidPayload()
        return path, _json_bytes(document), "application/json; charset=utf-8"
    fields = {"access_token", "type"} if path == _COVER else {"access_token"}
    if (not isinstance(query, dict) or set(query) != fields
            or not _text(query.get("access_token"), 4096)
            or path == _COVER and query.get("type") not in {"image", "video"}):
        raise InvalidPayload()
    if path == _COVER and query.get("type") == "video":
        if document is not None:
            raise InvalidPayload()
        _video_parts(body, headers)
        data, content_type = body, headers["Content-Type"]
    elif path in {_COVER, _INLINE}:
        if document is not None:
            raise InvalidPayload()
        # Officially, uploadimg accepts images below 1 MB; permanent-material
        # images may be larger (locally capped at 5 MB). JPEG is accepted on
        # uploadimg only, and only below that same 1 MB bound.
        if path == _INLINE:
            try:
                data, content_type = _multipart(body, headers, 999_999)
            except InvalidPayload:
                _jpeg_bytes(body, headers)
                data, content_type = body, headers["Content-Type"]
        else:
            data, content_type = _multipart(body, headers, 5_000_000)
    else:
        if body is not None or headers not in (None, {}):
            raise InvalidPayload()
        data, content_type = _json_bytes(document), "application/json; charset=utf-8"
    return path + "?" + urlencode(query), data, content_type


class _DeadlineRaw(io.RawIOBase):
    def __init__(self, owner):
        self.owner = owner

    def readable(self):
        return True

    def readinto(self, target):
        owner = self.owner
        owner.check_access()
        owner.raw.settimeout(_remaining(owner.deadline))
        remaining = owner.wire_limit + 1 - owner.read_bytes
        if remaining <= 0:
            raise ResultUnknown()
        data = owner.raw.recv(min(len(target), remaining))
        _remaining(owner.deadline)
        if not isinstance(data, bytes):
            raise ResultUnknown()
        owner.read_bytes += len(data)
        if owner.read_bytes > owner.wire_limit:
            raise ResultUnknown()
        target[:len(data)] = data
        return len(data)

    def close(self):
        # Closing the response stream releases the raw socket (see
        # _DeadlineSocket.close): the socket is closed when its last
        # stream closes after a deferred connection close, and directly
        # by the connection otherwise.
        if not self.closed:
            try:
                self.owner._stream_closed()
            finally:
                super().close()


class _DeadlineSocket:
    """Make HTTP header/body reads recheck one deadline between socket reads."""

    def __init__(self, raw, deadline, wire_limit, access_check=None):
        self.raw, self.deadline, self.wire_limit = raw, deadline, wire_limit
        self._access_check = access_check
        self.read_bytes = 0
        self._streams = 0
        self._close_deferred = False

    def check_access(self):
        if self._access_check is not None:
            self._access_check()

    def makefile(self, mode):
        if mode != "rb":
            raise ResultUnknown()
        self._streams += 1
        return io.BufferedReader(_DeadlineRaw(self), buffer_size=8192)

    def settimeout(self, value):
        self.raw.settimeout(min(value, _remaining(self.deadline)))

    def sendall(self, value):
        self.check_access()
        self.raw.settimeout(_remaining(self.deadline))
        self.raw.sendall(value)
        _remaining(self.deadline)

    def close(self):
        # http.client closes the connection as soon as a response with
        # `Connection: close` begins — before the body has been read —
        # and every real WeChat response carries that header. Closing the
        # raw socket here made every later socket operation fail with
        # EBADF on a real network (the memory wire's fake socket never
        # raised on a closed socket, so the tests could not see it). While
        # a response stream is open the close is therefore deferred to
        # the stream (_stream_closed); with no stream open — a teardown
        # before or outside any response — the socket closes at once.
        if self._streams:
            self._close_deferred = True
        else:
            self.raw.close()

    def _stream_closed(self):
        self._streams -= 1
        if self._streams <= 0 and self._close_deferred:
            self._close_deferred = False
            self.raw.close()


class _QuietResponse(http.client.HTTPResponse):
    # stdlib debug mode prints response lines/headers directly to stdout. Keep
    # this boundary quiet even if host-wide defaults or setters enable debug.
    @property
    def debuglevel(self):
        return 0

    @debuglevel.setter
    def debuglevel(self, _value):
        pass


class _Connection(http.client.HTTPSConnection):
    response_class = _QuietResponse

    @property
    def debuglevel(self):
        return 0

    @debuglevel.setter
    def debuglevel(self, _value):
        pass

    def set_debuglevel(self, _level):
        # HTTPConnection.send would otherwise print the credential query, token
        # request JSON and article body. This adapter never permits wire debug.
        pass

    def __init__(self, host, address, deadline, wire_limit, access_check=None):
        self._access_check = access_check
        self._check_access()
        context = _verified_context()
        self._check_access()
        super().__init__(host, port=443, timeout=_remaining(deadline), context=context)
        self.address, self.deadline = address, deadline
        self.network_socket = None
        self.wire_limit = wire_limit

    def _check_access(self):
        if self._access_check is not None:
            self._access_check()

    def connect(self):
        self._check_access()
        if (self._tunnel_host or self.host != _HOST or self.port != 443
                or not self._context.check_hostname
                or self._context.verify_mode != ssl.CERT_REQUIRED
                or getattr(self._context, "keylog_filename", None) not in (None, "")):
            raise CapabilityUnconfirmed()
        family, kind, protocol, _, target = self.address
        raw = socket.socket(family, kind, protocol)
        wrapped = None
        try:
            self._check_access()
            raw.settimeout(_remaining(self.deadline))
            raw.connect(target)
            self._check_access()
            raw.settimeout(_remaining(self.deadline))
            wrapped = self._context.wrap_socket(raw, server_hostname=self.host)
            self._check_access()
            if getattr(self._context, "keylog_filename", None) not in (None, ""):
                raise CapabilityUnconfirmed()
            self.sock = _DeadlineSocket(wrapped, self.deadline, self.wire_limit,
                                        access_check=self._check_access)
            self.network_socket = self.sock
        except BaseException:
            (wrapped if wrapped is not None else raw).close()
            raise


def _response_headers(response, maximum):
    values, total = {}, 0
    pairs = response.getheaders()
    if len(pairs) > 100:
        raise ResultUnknown()
    for key, value in pairs:
        if (not isinstance(key, str) or not isinstance(value, str)
                or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                or re.search(r"[\x00-\x1f\x7f]", value)):
            raise ResultUnknown()
        total += len(key) + len(value) + 4
        if total > _MAX_HEADERS:
            raise ResultUnknown()
        values.setdefault(key.lower(), []).append(value.strip())
    for key in ("content-type", "content-length", "transfer-encoding", "content-encoding"):
        if len(values.get(key, [])) > 1:
            raise ResultUnknown()
    if any(key in values for key in ("set-cookie", "set-cookie2", "www-authenticate",
                                     "proxy-authenticate")):
        raise ResultUnknown()
    if values.get("content-encoding", ["identity"])[0].lower() not in ("", "identity"):
        raise ResultUnknown()
    transfer = values.get("transfer-encoding", [""])[0].lower()
    if transfer not in ("", "chunked") or transfer and "content-length" in values:
        raise ResultUnknown()
    length = values.get("content-length", [None])[0]
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,12}", length):
            raise ResultUnknown()
        length = int(length)
        if length > maximum:
            raise ResultUnknown()
    content_type = values.get("content-type", [""])[0]
    # api.weixin.qq.com answers with an "encoding" parameter instead of the
    # standard "charset" ("application/json; encoding=utf-8", observed live
    # 2026-10-26); accepting only "charset" rejected every real response.
    # The draft endpoints answer "text/plain" with a JSON body (observed
    # live 2026-10-26 on draft/batchget), so that type is accepted too;
    # the body is still decoded as strict JSON by _decode either way.
    if not re.fullmatch(r"(?:application/json|text/plain)(?:\s*;\s*(?:charset|encoding)\s*=\s*\"?utf-8\"?)?",
                        content_type, re.I):
        raise ResultUnknown()
    return length


def _decode(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def constant(_):
        raise ValueError()

    try:
        result = jsonlib.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                               parse_constant=constant)
        _json_bytes(result)
        if "errcode" in result:
            error = result["errcode"]
            if type(error) is not int or not -(2 ** 31) <= error < 2 ** 31:
                raise ValueError()
            if error:
                # External errmsg and any echoed fields never cross the boundary.
                return {"errcode": error}
        result.pop("errmsg", None)
        return result
    except (ValueError, TypeError, RecursionError, UnicodeError, InvalidPayload):
        raise ResultUnknown() from None


class WechatHTTPS:
    simulation = False

    def __init__(self, account_fingerprint, *, allow_network=False, timeout=10,
                 max_bytes=1_000_000):
        if (not isinstance(account_fingerprint, str)
                or re.fullmatch(r"wechat-account-[a-f0-9]{64}", account_fingerprint) is None
                or type(allow_network) is not bool or type(timeout) not in (int, float)
                or not math.isfinite(timeout) or not 0 < timeout <= 60
                or type(max_bytes) is not int or not 1 <= max_bytes <= 1_000_000):
            raise InvalidPayload()
        self.account_fingerprint = self.server_identity = account_fingerprint
        self.allow_network, self.timeout, self.max_bytes = allow_network, timeout, max_bytes
        self.request_count = self.dns_lookups = 0
        self.calls = []

    def __repr__(self):
        return (f"WechatHTTPS(allow_network={self.allow_network!r}, "
                f"request_count={self.request_count}, dns_lookups={self.dns_lookups})")

    @property
    def network_calls(self):
        return self.request_count

    def check_access(self):
        if self.allow_network is not True:
            raise CapabilityUnconfirmed()
        return True

    def request(self, method, path, *, query=None, json=None, body=None, headers=None):
        # The opt-in gate precedes validation, DNS, TLS construction and all I/O.
        # Draft routes stay closed to freepublish and mass-send; publication uses
        # its own transport and never widens this allowlist.
        self.check_access()
        target, data, content_type = _request(method, path, query, json, body, headers)
        return self._dispatch(path, target, data, content_type)

    def _dispatch(self, path, target, data, content_type):
        self.check_access()
        event = {"method": "POST", "path": path, "request_bytes": len(data),
                 "response_bytes": 0, "status": "unknown"}
        self.calls.append(event)
        del self.calls[:-100]
        connection = response = None
        try:
            deadline = time.monotonic() + self.timeout
            self.dns_lookups += 1
            addresses = _resolve(_HOST, deadline)
            self.check_access()
            connection = _Connection(_HOST, addresses[0], deadline,
                                     self.max_bytes + _MAX_HEADERS + 8192,
                                     access_check=self.check_access)
            self.check_access()
            self.request_count += 1
            # http.client is used directly: no urllib opener/proxy/cookie/redirect.
            connection.request("POST", target, body=data, headers={
                "Content-Type": content_type, "Content-Length": str(len(data)),
                "Accept": "application/json", "Accept-Encoding": "identity",
                "User-Agent": "WechatContentStudio/0.1 draft-only", "Connection": "close"})
            connection.network_socket.settimeout(_remaining(deadline))
            response = connection.getresponse()
            _remaining(deadline)
            event["status"] = response.status
            if response.status != 200:
                raise ResultUnknown()
            length = _response_headers(response, self.max_bytes)
            chunks, size = [], 0
            # With a known Content-Length the loop must stop as soon as
            # the body is complete: the completing read1 closes the
            # response (and with it the raw socket), so one more deadline
            # re-arm on the socket would fail with EBADF on a real
            # network. Without a length, EOF still arrives as an empty
            # read1 inside the iteration that started with the socket
            # open.
            while length is None or size < length:
                connection.network_socket.settimeout(_remaining(deadline))
                chunk = response.read1(min(65_536, self.max_bytes + 1 - size))
                _remaining(deadline)
                if not isinstance(chunk, bytes):
                    raise ResultUnknown()
                if not chunk:
                    break
                size += len(chunk)
                event["response_bytes"] = size
                if size > self.max_bytes:
                    raise ResultUnknown()
                chunks.append(chunk)
            if not size or length is not None and length != size:
                raise ResultUnknown()
            result = _decode(b"".join(chunks))
            event["status"] = "ok"
            return result
        except Exception:
            # The request may already have committed; no fallback or retry exists.
            # Suppress chained exception text (URLs, tokens and server messages).
            raise ResultUnknown() from None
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
