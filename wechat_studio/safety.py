"""Small local boundaries; source data never becomes instructions or executable HTML."""

import hashlib
import ipaddress
import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit


_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "accesstoken", "refreshtoken", "key", "secret", "password", "apikey",
    "appsecret", "clientsecret", "authorization", "auth", "cookie",
})
_EMBEDDED_URL = re.compile(r"\b(?:https?|ftp|wss?)://[^\s<>\"'`\\]+", re.I)


def _query_key(value):
    return re.sub(r"[_\-\s]", "", value).lower()


def _screen_url_credentials(text):
    """Inspect embedded/encoded URLs as text, without fetching or echoing them."""
    current = text
    for _ in range(8):
        for match in _EMBEDDED_URL.finditer(current):
            url = match.group()
            authority = re.split(r"[/\?#]", url.split("://", 1)[1], maxsplit=1)[0]
            # Check the encoded authority before decoding the whole URL. An
            # encoded @ or slash must not turn a secret into an ordinary path.
            if "@" in unquote(authority):
                raise WorkflowError("credential_like_input")
            # Inspect nested query/fragment fields as well as the outer URL. This
            # preserves ordinary query values while refusing credential fields.
            for key in re.findall(r"[?&#;]([^?&;=#\s]+)=", url):
                if _query_key(unquote_plus(key)) in _SENSITIVE_QUERY_KEYS:
                    raise WorkflowError("credential_like_input")
        decoded = unquote(unescape(current))
        if decoded == current:
            return
        current = decoded
    # Deeply nested encodings are not accepted as a way to bypass inspection.
    if re.search(r"\b(?:https?|ftp|wss?)(?::|%[0-9a-f]{2})", current, re.I):
        raise WorkflowError("credential_like_input")


class WorkflowError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def safe_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise WorkflowError("invalid_id")
    return value


def reject_symlink_path(value):
    """Reject linked leaf/parents before writes or resolve; missing paths are allowed.

    macOS's two fixed filesystem aliases are accepted only at their exact canonical
    targets. A user-created link below either alias is still refused. This is an
    accidental-path safety boundary, not a defense against a hostile local race.
    """
    try:
        path = Path(value).absolute()
    except (TypeError, ValueError, OSError):
        raise WorkflowError("invalid_path") from None
    aliases = {Path("/tmp"): Path("/private/tmp"), Path("/var"): Path("/private/var")}
    try:
        for component in (path, *path.parents):
            if component.is_symlink():
                if component in aliases and component.resolve() == aliases[component]:
                    continue
                raise WorkflowError("symlink_path")
    except WorkflowError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise WorkflowError("invalid_path") from None
    return path


def screen_secrets(value):
    text = canonical(value)
    if re.search(r"sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
                 r"github_pat_[A-Za-z0-9_]{20,}|authorization\s*:\s*bearer\s+\S+|"
                 r"postgres(?:ql)?://[^\s]+:[^\s]+@|"
                 r"(?:access[_-]?token|refresh[_-]?token|app[_-]?secret|client[_-]?secret|"
                 r"api[_-]?key|password|authorization|cookie)\s*[\"']?\s*[:=]", text, re.I):
        raise WorkflowError("credential_like_input")
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            _screen_url_credentials(item)
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)


def https_url(value, allowed_domains=None):
    if not isinstance(value, str) or re.search(r"[\x00-\x20\x7f\\]", value):
        raise WorkflowError("invalid_source_url")
    try:
        p = urlsplit(value)
        host = p.hostname or ""
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443):
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", host):
                raise ValueError()
            if host.endswith((".localhost", ".local", ".internal")):
                raise ValueError()
        else:
            if not address.is_global:
                raise ValueError()
        if any(_query_key(k) in _SENSITIVE_QUERY_KEYS
               for k, _ in parse_qsl(p.query)):
            raise ValueError()
        if allowed_domains is not None:
            if (not isinstance(allowed_domains, (list, tuple, set, frozenset))
                    or not allowed_domains or len(allowed_domains) > 100):
                raise ValueError()
            domains = []
            for domain in allowed_domains:
                if not isinstance(domain, str) or not re.fullmatch(
                    r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", domain
                ):
                    raise ValueError()
                domains.append(domain.lower())
            if not any(host == d or host.endswith("." + d) for d in domains):
                raise ValueError()
    except (ValueError, TypeError):
        raise WorkflowError("invalid_source_url") from None
    screen_secrets(value)
    return value


def aware_time(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if t.tzinfo is None:
            raise ValueError()
        return t
    except (ValueError, TypeError, AttributeError):
        raise WorkflowError("ambiguous_time") from None


def money(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkflowError("invalid_cost")
    if not math.isfinite(value) or value < 0:
        raise WorkflowError("invalid_cost")
    return int(round(value * 1_000_000))


def load_json(path):
    p = reject_symlink_path(path)
    if p.is_symlink() or not p.is_file() or p.stat().st_size > 500_000:
        raise WorkflowError("invalid_input_file")
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
        screen_secrets(value)
        return value
    except (json.JSONDecodeError, UnicodeError):
        raise WorkflowError("invalid_json") from None


def atomic_json(path, value, *, overwrite=True):
    p = reject_symlink_path(path)
    if p.is_symlink():
        raise WorkflowError("symlink_output")
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".wechat-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        if overwrite:
            os.replace(tmp, p)
        else:
            # Atomic no-clobber publication on the same filesystem. Checking
            # exists() alone would lose a race with another writer.
            try:
                os.link(tmp, p)
            except FileExistsError:
                raise WorkflowError("output_already_exists") from None
    finally:
        Path(tmp).unlink(missing_ok=True)
