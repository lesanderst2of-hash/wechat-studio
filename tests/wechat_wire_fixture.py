"""Memory-only WeChat-shaped wire server: no listening socket or real network.

Fake IDs and URLs merely exercise response shapes; they are not account evidence.
Recorded requests omit token queries, token request bodies and all header values.
"""

import copy
from contextlib import contextmanager
import io
import json
import socket
import ssl
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch


TOKEN = "/cgi-bin/stable_token"
COVER = "/cgi-bin/material/add_material"
INLINE = "/cgi-bin/media/uploadimg"
ADD = "/cgi-bin/draft/add"
UPDATE = "/cgi-bin/draft/update"
GET = "/cgi-bin/draft/get"
LIST = "/cgi-bin/draft/batchget"
PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))]


class MemoryWechat:
    """State survives adapter restarts, independently of its operation journal."""

    def __init__(self):
        self.drafts, self.calls, self.faults = {}, [], {}
        self.token_count = self.media_count = self.draft_count = 0
        self.current_token = None
        self.article_mutator = None
        self.extra_read_fields = True

    def count(self, path):
        return sum(call["path"] == path for call in self.calls)

    def fault(self, path, *actions):
        self.faults.setdefault(path, []).extend(actions)

    def seed(self, article):
        self.draft_count += 1
        mid = "Opaque/News-" + str(self.draft_count) + "+=="
        self.drafts[mid] = copy.deepcopy(article)
        return mid

    def article(self, media_id):
        article = copy.deepcopy(self.drafts[media_id])
        if self.extra_read_fields:
            article.update({"url": "https://mp.weixin.qq.com/s/MEMORY_ONLY",
                            "thumb_url": "https://mmbiz.qpic.cn/mmbiz_png/ReadOnly/0?wx_fmt=png",
                            "is_deleted": False, "copyright_type": 0})
        return self.article_mutator(article) if self.article_mutator else article

    def handle(self, request):
        head, separator, body = request.partition(b"\r\n\r\n")
        if not separator:
            raise AssertionError("incomplete memory request")
        lines = head.decode("ascii").split("\r\n")
        method, target, version = lines[0].split(" ")
        headers = {}
        for line in lines[1:]:
            key, value = line.split(":", 1)
            headers[key.lower()] = value.strip()
        if method != "POST" or version != "HTTP/1.1" or headers.get("host") != "api.weixin.qq.com":
            raise AssertionError("unexpected request boundary")
        if len(body) != int(headers["content-length"]):
            raise AssertionError("incomplete memory request body")
        parsed = urlsplit(target)
        path, query = parsed.path, parse_qs(parsed.query)
        document = json.loads(body) if headers["content-type"].startswith("application/json") else None
        self.calls.append({"method": method, "path": path, "request_bytes": len(body),
                           "multipart": document is None,
                           "document": None if path == TOKEN else copy.deepcopy(document)})
        actions = self.faults.get(path, [])
        action = actions.pop(0) if actions else None
        if action == "unknown_before":
            raise TimeoutError("memory timeout with private diagnostics")
        if action == "auth":
            return {"errcode": 42001, "errmsg": "memory token rejected"}
        if action == "quota":
            return {"errcode": 45009, "errmsg": "memory quota"}
        if action == "reject":
            return {"errcode": 48001, "errmsg": "memory unconfirmed permission"}
        if isinstance(action, dict):
            return copy.deepcopy(action)
        if path == TOKEN:
            if (query or document.get("grant_type") != "client_credential"
                    or document.get("force_refresh") is not False):
                raise AssertionError("invalid token request")
            self.token_count += 1
            self.current_token = "MEMORY_ONLY_ACCESS_" + str(self.token_count)
            response = {"access_token": self.current_token, "expires_in": 7200}
        elif query.get("access_token") != [self.current_token]:
            response = {"errcode": 40014, "errmsg": "memory invalid token"}
        elif path in {COVER, INLINE}:
            if (document is not None or b"\x89PNG\r\n\x1a\n" not in body
                    or not headers["content-type"].startswith("multipart/form-data; boundary=")):
                raise AssertionError("expected bounded multipart PNG")
            if path == COVER and query.get("type") != ["image"]:
                raise AssertionError("expected permanent image type")
            self.media_count += 1
            url = "https://mmbiz.qpic.cn/mmbiz_png/MemoryImage" + str(self.media_count) + "/640?wx_fmt=png"
            response = ({"media_id": "Opaque/Cover-" + str(self.media_count) + "+==", "url": url}
                        if path == COVER else {"url": url})
        elif path == ADD:
            response = {"media_id": self.seed(document["articles"][0]), "created_at": 1_761_000_000}
        elif path == UPDATE:
            self.drafts[document["media_id"]] = copy.deepcopy(document["articles"])
            response = {"errcode": 0, "errmsg": "ok"}
        elif path == GET:
            mid = document["media_id"]
            response = ({"news_item": [self.article(mid)], "create_time": 1_761_000_000,
                         "update_time": 1_761_000_001}
                        if mid in self.drafts else {"errcode": 40007, "errmsg": "memory absent"})
        elif path == LIST:
            rows = sorted(self.drafts)[document["offset"]:document["offset"] + document["count"]]
            items = [{"media_id": mid, "update_time": 1_761_000_001,
                      **({"content": {"news_item": [self.article(mid)]}}
                         if document["no_content"] == 0 else {})} for mid in rows]
            response = {"total_count": len(self.drafts), "item_count": len(items), "item": items}
        else:
            raise AssertionError("unrecognized memory endpoint")
        if action == "unknown_after":
            raise TimeoutError("memory connection lost after accepted request")
        return response


class MemorySocket:
    def __init__(self, server):
        self.server, self.sent, self.targets, self.timeouts = server, [], [], []
        self.closed = False
        self.stream = None

    def connect(self, address):
        self.targets.append(address)

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, maximum):
        if self.stream is None:
            response = self.server.handle(b"".join(self.sent))
            data = json.dumps(response, ensure_ascii=False).encode("utf-8")
            header = ("HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n"
                      "Content-Length: " + str(len(data)) + "\r\nConnection: close\r\n\r\n").encode()
            self.stream = io.BytesIO(header + data)
        return self.stream.read(maximum)

    def close(self):
        self.closed = True


class VerifiedContext:
    check_hostname = True
    verify_mode = ssl.CERT_REQUIRED

    def wrap_socket(self, raw, *, server_hostname):
        if server_hostname != "api.weixin.qq.com":
            raise AssertionError("unexpected TLS server name")
        return raw


@contextmanager
def memory_wechat(server):
    sockets = []

    def new_socket(*args, **kwargs):
        result = MemorySocket(server)
        sockets.append(result)
        return result

    with patch("wechat_studio.http_reader.socket.getaddrinfo", return_value=PUBLIC) as dns, \
         patch("wechat_studio.http_reader.socket.socket", side_effect=new_socket), \
         patch("wechat_studio.wechat_http._verified_context", side_effect=VerifiedContext):
        yield {"sockets": sockets, "dns": dns}
