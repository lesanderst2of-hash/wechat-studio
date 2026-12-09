"""Local credential providers for the WeChat token callback protocol.

The token manager in :mod:`wechat_studio.wechat_tokens` accepts any zero-argument
callable returning :class:`WechatCredentials`, but the package deliberately shipped
without an implementation: nothing discovered, read, or persisted credentials.
This module is the missing local entry point. It still performs no network IO,
never writes credentials anywhere, and never enables a runtime path by itself.

Two providers are supplied:

* :class:`FileCredentialProvider` reads a small JSON document from a file the
  operator keeps outside the repository and outside every state directory.
  The file is opened with ``O_NOFOLLOW``, must be a regular file, and must be
  readable only by its owner (mode bits ``0o077`` clear). Its schema is exactly
  ``{"app_id": ..., "app_secret": ...}``; unlike ordinary inputs it is *not*
  passed through ``safety.screen_secrets``, because that screen exists to keep
  secrets out of profiles and content, and would reject this file by design.
* :class:`PromptCredentialProvider` asks interactively through ``getpass`` so a
  one-shot CLI invocation can proceed without any credential file at rest.

Credential values never appear in ``repr``, status output, or exception text:
every error raised here is an :class:`AdapterError` carrying only a fixed code.
"""

import getpass
import json
import os
import stat
from pathlib import Path

from .adapter import AdapterError
from .safety import reject_symlink_path
from .wechat_connection import VERSION, connection_plan, connection_profile
from .wechat_tokens import (CredentialAccountMismatch, InvalidCredentials,
                            WechatCredentials, account_fingerprint)

__all__ = [
    "CredentialFileRejected",
    "CredentialProviderError",
    "FileCredentialProvider",
    "PromptCredentialProvider",
    "account_fingerprint",
    "connect_account",
]

_MAX_CREDENTIAL_FILE_BYTES = 65_536
_CREDENTIAL_KEYS = frozenset({"app_id", "app_secret"})


class CredentialProviderError(AdapterError):
    code = "wechat_credential_provider_error"


class CredentialFileRejected(CredentialProviderError):
    code = "wechat_credential_file_rejected"


def _package_root():
    """Directory that contains the ``wechat_studio`` package (the repo root)."""
    return Path(__file__).resolve().parents[1]


def _inside(path, root):
    return path == root or root in path.parents


class FileCredentialProvider:
    """Zero-argument credential callback backed by one owner-only local file.

    The file is re-read and re-validated on every call, matching the token
    manager's refresh behaviour: replacing or tightening the file takes effect
    without restarting, and a file that becomes linked, loosened, or malformed
    stops the next read instead of being silently trusted.
    """

    kind = "file"

    def __init__(self, path, *, forbidden_roots=()):
        self._path = path
        roots = {_package_root()}
        roots.update(Path(root) for root in forbidden_roots)
        self._forbidden_roots = tuple(roots)

    def __repr__(self):
        return "FileCredentialProvider(local-file)"

    __str__ = __repr__

    def _read_document(self):
        try:
            candidate = reject_symlink_path(self._path)
        except Exception:
            raise CredentialFileRejected() from None
        resolved = candidate.resolve()
        for root in self._forbidden_roots:
            try:
                root = root.resolve()
            except (OSError, RuntimeError):
                continue
            if _inside(resolved, root):
                raise CredentialFileRejected()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(resolved, flags)
        except OSError:
            raise CredentialFileRejected() from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise CredentialFileRejected()
            if not 0 < info.st_size <= _MAX_CREDENTIAL_FILE_BYTES:
                raise CredentialFileRejected()
            chunks = []
            remaining = info.st_size
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    raise CredentialFileRejected()
                chunks.append(chunk)
                remaining -= len(chunk)
        finally:
            os.close(descriptor)
        try:
            document = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeError, ValueError):
            raise CredentialFileRejected() from None
        if not isinstance(document, dict) or set(document) != _CREDENTIAL_KEYS:
            raise CredentialFileRejected()
        return document

    def __call__(self):
        document = self._read_document()
        return WechatCredentials(document["app_id"], document["app_secret"])


class PromptCredentialProvider:
    """Zero-argument credential callback using hidden interactive input."""

    kind = "prompt"

    def __repr__(self):
        return "PromptCredentialProvider(interactive)"

    __str__ = __repr__

    def __call__(self):
        app_id = getpass.getpass("WeChat AppID: ")
        app_secret = getpass.getpass("WeChat AppSecret: ")
        return WechatCredentials(app_id, app_secret)


def connect_account(profile_value, provider, *, provider_kind):
    """Verify a local provider against a non-secret connection profile.

    Returns the ``wechat-connect`` status mapping. No network call is made, no
    state is written, and no runtime gate is lifted: a fingerprint match only
    proves the operator's local credentials belong to the declared account.
    Credential problems raise the provider's fixed-code errors unchanged.
    """
    profile = connection_profile(profile_value)
    plan = connection_plan(profile)
    remaining = list(plan["blockers"])
    status = {
        "version": VERSION,
        "provider": provider_kind,
        "provider_connected": False,
        "account_fingerprint": profile["account_fingerprint"],
        "provider_account_fingerprint": None,
        "fingerprint_match": False,
        "credentials_read": False,
        "network_calls": 0,
        "state_mutations": 0,
        "runtime_enabled": False,
        "ready_for_real_drafts": False,
        "real_uploads": 0,
        "blockers": remaining,
        "notes": ["credentials_values_never_printed_logged_or_persisted",
                  "this_check_performs_no_network_calls_and_enables_no_runtime",
                  "configuration_is_not_proof_of_account_permission"],
    }
    if profile["account_fingerprint"] is None:
        # Without a declared account there is nothing to verify against; do
        # not read credentials at all in that case. connection_plan already
        # lists account_identity_confirmation among the blockers.
        status["blockers"] = remaining
        return status
    credentials = provider()
    if not isinstance(credentials, WechatCredentials):
        raise InvalidCredentials()
    status["credentials_read"] = True
    status["provider_connected"] = True
    provider_fingerprint = account_fingerprint(credentials.app_id)
    status["provider_account_fingerprint"] = provider_fingerprint
    status["fingerprint_match"] = provider_fingerprint == profile["account_fingerprint"]
    if not status["fingerprint_match"]:
        status["blockers"] = [CredentialAccountMismatch.code] + remaining
    else:
        status["blockers"] = remaining
    return status
