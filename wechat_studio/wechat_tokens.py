"""Explicit, account-bound WeChat token acquisition with memory-only caching.

Nothing here discovers credentials, reads environment/files, opens a socket, or
persists a token. A caller must supply both a credential callback and a transport,
and opt in to reading that callback. The stable_token convention was verified
against the official documentation on 2026-10-25 (see
docs/wechat-contract-verification.md); account permission remains a separate
operator confirmation. Local TTL limits are conservative cache settings, not
statements about platform lifetimes or permissions.

The manager never refreshes with force_refresh=True and never replays a draft or
media request. A caller receiving an authentication error must distinguish a
confirmed rejection from an ambiguous write outcome before taking another action.
"""

import hashlib
import math
import os
import re
import threading
import time
import weakref
from dataclasses import dataclass

from .adapter import AdapterError, IPNotWhitelisted


class CredentialsUnavailable(AdapterError):
    code = "wechat_credentials_disabled"


class InvalidCredentials(AdapterError):
    code = "invalid_wechat_credentials"


class CredentialAccountMismatch(AdapterError):
    code = "wechat_credential_account_mismatch"


class InvalidTokenConfiguration(AdapterError):
    code = "invalid_wechat_token_configuration"


class TokenRequestFailed(AdapterError):
    code = "wechat_token_request_failed"


class InvalidTokenResponse(AdapterError):
    code = "invalid_wechat_token_response"


class TokenRefreshCooldown(AdapterError):
    code = "wechat_token_refresh_cooldown"


def _credential_text(value, maximum):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= maximum
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _sendable_credential(value, maximum):
    # Match the reviewed HTTPS request boundary, not an asserted platform limit.
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and all(32 < ord(char) < 127 for char in value))


def account_fingerprint(app_id):
    """One-way account binding; do not use the AppSecret as an identity key."""
    if not _credential_text(app_id, 512):
        raise InvalidCredentials()
    try:
        return "wechat-account-" + hashlib.sha256(app_id.encode("utf-8")).hexdigest()
    except (UnicodeError, ValueError):
        raise InvalidCredentials() from None


@dataclass(frozen=True, slots=True, repr=False)
class WechatCredentials:
    app_id: str
    app_secret: str

    def __post_init__(self):
        if (not _sendable_credential(self.app_id, 128)
                or not _sendable_credential(self.app_secret, 256)):
            raise InvalidCredentials()

    def __repr__(self):
        return "WechatCredentials(app_id=[REDACTED], app_secret=[REDACTED])"

    __str__ = __repr__


def _finite_setting(value, *, minimum, maximum):
    try:
        return (type(value) in (int, float) and math.isfinite(value)
                and minimum <= value <= maximum)
    except (OverflowError, ValueError):
        return False


class TokenManager:
    """Thread-safe, single-flight token cache, disabled until explicitly enabled.

    Transport.check_access() must be a local authorization check and is invoked
    before every cache access as well as before credential acquisition. The lock
    serializes acquisition; failed attempts set a bounded cooldown so waiting
    threads do not launch successive failed refreshes. Cache state is discarded
    in a forked child. No exception objects or external response text are stored.
    """

    def __init__(self, transport, credential_provider, *, allow_credentials=False,
                 clock=time.monotonic, refresh_margin=120, max_ttl_seconds=7200,
                 failure_cooldown=5):
        if (type(allow_credentials) is not bool or not callable(credential_provider)
                or not callable(clock)
                or not _finite_setting(refresh_margin, minimum=0, maximum=86400)
                or type(max_ttl_seconds) is not int or not 1 <= max_ttl_seconds <= 86400
                or not _finite_setting(failure_cooldown, minimum=0.01, maximum=300)):
            raise InvalidTokenConfiguration()
        try:
            bound_account = transport.account_fingerprint
            valid_transport = callable(transport.check_access) and callable(transport.request)
        except Exception:
            raise InvalidTokenConfiguration() from None
        if (not isinstance(bound_account, str)
                or re.fullmatch(r"wechat-account-[a-f0-9]{64}", bound_account) is None
                or not valid_transport):
            raise InvalidTokenConfiguration()
        self._transport = transport
        self._credential_provider = credential_provider
        self._allow_credentials = allow_credentials
        self._clock = clock
        self._refresh_margin = float(refresh_margin)
        self._max_ttl = max_ttl_seconds
        self._failure_cooldown = float(failure_cooldown)
        self.account_fingerprint = bound_account
        self._lock = threading.Lock()
        self._pid = os.getpid()
        self._token = None
        self._expires_at = None
        self._refresh_at = None
        self._retry_at = None
        self._credential_reads = 0
        self._requests = 0
        self._successes = 0
        self._failures = 0
        self._cache_hits = 0
        self._invalidations = 0
        self._fork_resets = 0
        # Retain only a weak reference in the process-wide fork registry.
        if hasattr(os, "register_at_fork"):
            manager_ref = weakref.ref(self)

            def reset_child():
                manager = manager_ref()
                if manager is not None:
                    manager._reset_after_fork()

            os.register_at_fork(after_in_child=reset_child)

    def __repr__(self):
        return ("TokenManager(account=" + self.account_fingerprint
                + ", credentials_enabled=" + str(self._allow_credentials) + ")")

    def _reset_after_fork(self):
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._drop_cache()
        self._retry_at = None
        self._fork_resets += 1

    def _ensure_process(self):
        if self._pid != os.getpid():
            self._reset_after_fork()

    def _drop_cache(self):
        self._token = None
        self._expires_at = None
        self._refresh_at = None

    def _now(self):
        try:
            value = self._clock()
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError()
            return float(value)
        except Exception:
            raise InvalidTokenConfiguration() from None

    def _check_access(self):
        if not self._allow_credentials:
            raise CredentialsUnavailable()
        try:
            if self._transport.account_fingerprint != self.account_fingerprint:
                raise CredentialAccountMismatch()
            if self._transport.check_access() is False:
                raise CredentialsUnavailable()
        except CredentialAccountMismatch:
            raise CredentialAccountMismatch() from None
        except Exception:
            raise CredentialsUnavailable() from None

    @staticmethod
    def _response(response):
        if not isinstance(response, dict):
            raise InvalidTokenResponse()
        if "errcode" in response:
            if type(response["errcode"]) is not int:
                raise InvalidTokenResponse()
            if response["errcode"] != 0:
                if response["errcode"] == 40164:
                    # Officially documented: the calling IP is not whitelisted.
                    raise IPNotWhitelisted()
                raise TokenRequestFailed()
        token = response.get("access_token")
        ttl = response.get("expires_in")
        if (not isinstance(token, str) or not 1 <= len(token) <= 4096
                or not token.isascii() or any(char.isspace() or ord(char) < 32
                                            or ord(char) == 127 for char in token)
                or type(ttl) is not int or ttl <= 0):
            raise InvalidTokenResponse()
        return token, ttl

    def get_token(self):
        self._ensure_process()
        with self._lock:
            self._check_access()
            started = self._now()
            if self._token is not None and started < self._refresh_at:
                self._cache_hits += 1
                return self._token
            if self._retry_at is not None and started < self._retry_at:
                raise TokenRefreshCooldown()
            # An early refresh failure must never revive a stale cache entry.
            self._drop_cache()
            try:
                self._credential_reads += 1
                try:
                    credentials = self._credential_provider()
                except Exception:
                    raise TokenRequestFailed() from None
                if not isinstance(credentials, WechatCredentials):
                    raise InvalidCredentials()
                if account_fingerprint(credentials.app_id) != self.account_fingerprint:
                    raise CredentialAccountMismatch()
                # Gate a second time immediately before the request. The provider
                # may itself take time or the caller may have revoked access.
                self._check_access()
                self._requests += 1
                try:
                    response = self._transport.request("POST", "/cgi-bin/stable_token", json={
                        "grant_type": "client_credential", "appid": credentials.app_id,
                        "secret": credentials.app_secret, "force_refresh": False})
                except Exception:
                    raise TokenRequestFailed() from None
                token, reported_ttl = self._response(response)
                ttl = min(reported_ttl, self._max_ttl)
                # At most 20% of short lifetimes is reserved for early refresh.
                # A one-second test TTL therefore does not immediately loop.
                expires_at = started + ttl
                refresh_at = expires_at - min(self._refresh_margin, ttl * 0.2)
                completed = self._now()
                if completed >= refresh_at:
                    raise InvalidTokenResponse()
                self._token = token
                self._expires_at = expires_at
                self._refresh_at = refresh_at
                self._retry_at = None
                self._successes += 1
                return token
            except (InvalidCredentials, CredentialAccountMismatch, CredentialsUnavailable,
                    IPNotWhitelisted, TokenRequestFailed, InvalidTokenResponse,
                    InvalidTokenConfiguration) as failure:
                self._drop_cache()
                self._failures += 1
                # Use the known-safe start if a broken injected clock fails again.
                try:
                    failed_at = self._now()
                except InvalidTokenConfiguration:
                    failed_at = started
                self._retry_at = failed_at + self._failure_cooldown
                raise type(failure)() from None
            except Exception:
                self._drop_cache()
                self._failures += 1
                self._retry_at = started + self._failure_cooldown
                raise TokenRequestFailed() from None

    def invalidate(self, token):
        """Invalidate exactly the rejected token; a late error cannot clear a new one."""
        self._ensure_process()
        with self._lock:
            if isinstance(token, str) and self._token is not None and token == self._token:
                self._drop_cache()
                self._invalidations += 1
                return True
            return False

    def status(self):
        self._ensure_process()
        with self._lock:
            now = self._now()
            return {
                "account_fingerprint": self.account_fingerprint,
                "credentials_enabled": self._allow_credentials,
                "cache_valid": self._token is not None and now < self._refresh_at,
                "seconds_until_refresh": (None if self._refresh_at is None else
                                          max(0.0, self._refresh_at - now)),
                "seconds_until_expiry": (None if self._expires_at is None else
                                         max(0.0, self._expires_at - now)),
                "retry_after_seconds": (0.0 if self._retry_at is None else
                                        max(0.0, self._retry_at - now)),
                "credential_reads": self._credential_reads,
                "token_requests": self._requests,
                "refresh_successes": self._successes,
                "refresh_failures": self._failures,
                "cache_hits": self._cache_hits,
                "invalidations": self._invalidations,
                "fork_resets": self._fork_resets,
            }
