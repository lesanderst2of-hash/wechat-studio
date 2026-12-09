"""Memory-only token tests; fake credentials/transport, no real network or account."""

import hashlib
import json
import threading
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from wechat_studio.adapter import IPNotWhitelisted
from wechat_studio.wechat_tokens import (
    CredentialAccountMismatch, CredentialsUnavailable, InvalidCredentials,
    InvalidTokenConfiguration, InvalidTokenResponse, TokenManager,
    TokenRefreshCooldown, TokenRequestFailed, WechatCredentials, account_fingerprint,
)


APP_ID = "FAKE_TEST_ACCOUNT_NEVER_A_CREDENTIAL"
SECRET = "FAKE_TEST_SECRET_NEVER_A_CREDENTIAL"
TOKEN = "FAKE_TEST_TOKEN_NEVER_A_CREDENTIAL"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeTransport:
    def __init__(self):
        self.account_fingerprint = account_fingerprint(APP_ID)
        self.calls = []
        self.access_checks = 0
        self.allowed = True
        self.response = {"access_token": TOKEN, "expires_in": 7200}
        self.failure = None
        self.before_response = None

    def check_access(self):
        self.access_checks += 1
        if not self.allowed:
            raise RuntimeError(SECRET)

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if self.before_response:
            self.before_response()
        if self.failure:
            raise self.failure
        return self.response


class TokenManagerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.transport = FakeTransport()
        self.provider = mock.Mock(return_value=WechatCredentials(APP_ID, SECRET))

    def manager(self, **kwargs):
        return TokenManager(self.transport, self.provider, allow_credentials=True,
                            clock=self.clock, **kwargs)

    def test_credentials_repr_and_str_hide_both_values(self):
        credentials = WechatCredentials(APP_ID, SECRET)
        for text in (repr(credentials), str(credentials)):
            self.assertNotIn(APP_ID, text)
            self.assertNotIn(SECRET, text)
            self.assertIn("REDACTED", text)
        with self.assertRaises(AttributeError):
            credentials.app_secret = "changed"

    def test_fingerprint_has_exact_requested_full_sha256_binding(self):
        expected = "wechat-account-" + hashlib.sha256(APP_ID.encode("utf-8")).hexdigest()
        self.assertEqual(account_fingerprint(APP_ID), expected)
        self.assertEqual(len(expected), 79)
        self.assertNotEqual(account_fingerprint(APP_ID + "-other"), expected)

    def test_unicode_account_fingerprint_is_utf8(self):
        app_id = "仅测试账号"
        self.assertEqual(account_fingerprint(app_id), "wechat-account-" +
                         hashlib.sha256(app_id.encode("utf-8")).hexdigest())

    def test_invalid_credentials_have_fixed_messages(self):
        for app_id, secret in (("", SECRET), (APP_ID, ""), (APP_ID, "\n" + SECRET),
                               (APP_ID, 5), (False, SECRET), ("a" * 129, SECRET),
                               (APP_ID, "s" * 257), ("非ASCII", SECRET),
                               (APP_ID, "非ASCII"), ("has space", SECRET),
                               (APP_ID, "has space"), (APP_ID, SECRET + "\x7f")):
            with self.subTest(app_id=type(app_id).__name__, secret=type(secret).__name__):
                with self.assertRaises(InvalidCredentials) as caught:
                    WechatCredentials(app_id, secret)
                self.assertEqual(str(caught.exception), "invalid_wechat_credentials")
        with self.assertRaises(InvalidCredentials):
            account_fingerprint("\ud800")

    def test_credentials_accept_exact_local_wire_size_boundaries(self):
        credentials = WechatCredentials("a" * 128, "s" * 256)
        self.assertEqual(len(credentials.app_id), 128)
        self.assertEqual(len(credentials.app_secret), 256)
        # The fingerprint helper remains UTF-8 and independent of sendable DTOs.
        self.assertTrue(account_fingerprint("a" * 512).startswith("wechat-account-"))

    def test_credentials_reject_non_sendable_ascii_without_echoing_values(self):
        for char in (" ", "\t", "\r", "\n", "\x00", "\x1f", "\x7f", "é"):
            for app_id, secret in ((APP_ID + char, SECRET), (APP_ID, SECRET + char)):
                with self.subTest(character=ord(char), changed_app_id=app_id != APP_ID):
                    try:
                        WechatCredentials(app_id, secret)
                    except InvalidCredentials as error:
                        rendered = str(error) + traceback.format_exc()
                        self.assertNotIn(APP_ID, rendered)
                        self.assertNotIn(SECRET, rendered)
                    else:
                        self.fail("non-sendable credential accepted")

    def test_default_disabled_does_not_read_provider_or_transport(self):
        manager = TokenManager(self.transport, self.provider, clock=self.clock)
        with self.assertRaises(CredentialsUnavailable):
            manager.get_token()
        self.provider.assert_not_called()
        self.assertEqual(self.transport.access_checks, 0)
        self.assertEqual(self.transport.calls, [])

    def test_access_gate_precedes_provider(self):
        self.transport.allowed = False
        manager = self.manager()
        with self.assertRaises(CredentialsUnavailable):
            manager.get_token()
        self.provider.assert_not_called()
        self.assertEqual(self.transport.calls, [])

    def test_false_access_gate_result_is_denied(self):
        self.transport.check_access = lambda: False
        with self.assertRaises(CredentialsUnavailable):
            self.manager().get_token()
        self.provider.assert_not_called()

    def test_cache_hits_still_check_access_gate(self):
        manager = self.manager()
        self.assertEqual(manager.get_token(), TOKEN)
        self.transport.allowed = False
        with self.assertRaises(CredentialsUnavailable):
            manager.get_token()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.provider.call_count, 1)

    def test_provider_cannot_revoke_access_then_dispatch(self):
        def provider():
            self.transport.allowed = False
            return WechatCredentials(APP_ID, SECRET)
        manager = TokenManager(self.transport, provider, allow_credentials=True, clock=self.clock)
        with self.assertRaises(CredentialsUnavailable):
            manager.get_token()
        self.assertEqual(self.transport.calls, [])

    def test_wrong_account_prevents_request(self):
        self.provider.return_value = WechatCredentials("FAKE_OTHER_ACCOUNT", SECRET)
        manager = self.manager()
        with self.assertRaises(CredentialAccountMismatch):
            manager.get_token()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(manager.status()["refresh_failures"], 1)

    def test_changed_transport_account_is_denied_before_provider(self):
        manager = self.manager()
        self.transport.account_fingerprint = account_fingerprint("FAKE_OTHER_ACCOUNT")
        with self.assertRaises(CredentialAccountMismatch):
            manager.get_token()
        self.provider.assert_not_called()
        self.assertEqual(self.transport.calls, [])

    def test_only_explicit_credentials_objects_are_accepted(self):
        self.provider.return_value = {"app_id": APP_ID, "app_secret": SECRET}
        with self.assertRaises(InvalidCredentials):
            self.manager().get_token()
        self.assertEqual(self.transport.calls, [])

    def test_success_uses_post_stable_token_force_false_and_memory_cache(self):
        manager = self.manager()
        self.assertEqual(manager.get_token(), TOKEN)
        self.assertEqual(manager.get_token(), TOKEN)
        self.assertEqual(self.transport.calls, [("POST", "/cgi-bin/stable_token", {"json": {
            "grant_type": "client_credential", "appid": APP_ID, "secret": SECRET,
            "force_refresh": False}})])
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(manager.status()["cache_hits"], 1)

    def test_refresh_at_conservative_margin_and_token_rotation(self):
        manager = self.manager()
        manager.get_token()
        self.clock.now += 7079
        self.assertEqual(manager.get_token(), TOKEN)
        self.clock.now += 1
        self.transport.response = {"access_token": TOKEN + "-NEW", "expires_in": 7200}
        self.assertEqual(manager.get_token(), TOKEN + "-NEW")
        self.assertEqual(len(self.transport.calls), 2)

    def test_short_ttl_uses_proportional_margin_without_immediate_loop(self):
        self.transport.response["expires_in"] = 1
        manager = self.manager()
        for _ in range(10):
            self.assertEqual(manager.get_token(), TOKEN)
        self.assertEqual(len(self.transport.calls), 1)
        self.clock.now += 0.79
        manager.get_token()
        self.assertEqual(len(self.transport.calls), 1)
        self.clock.now += 0.02
        manager.get_token()
        self.assertEqual(len(self.transport.calls), 2)

    def test_local_max_ttl_caps_untrusted_reported_lifetime(self):
        self.transport.response["expires_in"] = 10 ** 100
        manager = self.manager(max_ttl_seconds=1000)
        manager.get_token()
        self.assertEqual(manager.status()["seconds_until_expiry"], 1000)
        self.assertEqual(manager.status()["seconds_until_refresh"], 880)

    def test_zero_refresh_margin_still_expires_at_ttl_boundary(self):
        self.transport.response["expires_in"] = 5
        manager = self.manager(refresh_margin=0)
        manager.get_token()
        self.clock.now += 5
        manager.get_token()
        self.assertEqual(len(self.transport.calls), 2)

    def test_elapsed_request_cannot_return_already_stale_token(self):
        self.transport.response["expires_in"] = 1
        self.transport.before_response = lambda: setattr(self.clock, "now", self.clock.now + 1)
        manager = self.manager()
        with self.assertRaises(InvalidTokenResponse):
            manager.get_token()
        self.assertFalse(manager.status()["cache_valid"])

    def test_invalid_token_responses_are_not_cached(self):
        cases = [None, [], {}, {"access_token": TOKEN}, {"expires_in": 7200},
                 {"access_token": TOKEN, "expires_in": True},
                 {"access_token": TOKEN, "expires_in": 0},
                 {"access_token": TOKEN, "expires_in": -1},
                 {"access_token": TOKEN, "expires_in": 10.0},
                 {"access_token": TOKEN, "expires_in": "7200"},
                 {"access_token": "", "expires_in": 1},
                 {"access_token": TOKEN + "\n", "expires_in": 1},
                 {"access_token": "非ASCII", "expires_in": 1},
                 {"access_token": TOKEN, "expires_in": 1, "errcode": False}]
        for response in cases:
            with self.subTest(response_type=type(response).__name__):
                self.transport.response = response
                manager = self.manager()
                with self.assertRaises(InvalidTokenResponse):
                    manager.get_token()
                self.assertFalse(manager.status()["cache_valid"])
                self.assertEqual(manager.status()["refresh_successes"], 0)

    def test_token_length_boundary_matches_local_https_request_limit(self):
        self.transport.response = {"access_token": "t" * 4096, "expires_in": 7200}
        manager = self.manager()
        self.assertEqual(len(manager.get_token()), 4096)
        self.assertTrue(manager.status()["cache_valid"])
        for length in (4097, 8192, 8193):
            with self.subTest(length=length):
                self.transport.response = {"access_token": "t" * length, "expires_in": 7200}
                manager = self.manager()
                with self.assertRaises(InvalidTokenResponse):
                    manager.get_token()
                self.assertFalse(manager.status()["cache_valid"])
                self.assertEqual(manager.status()["refresh_successes"], 0)

    def test_token_characters_match_sendable_local_wire_boundary(self):
        for char in (" ", "\t", "\r", "\n", "\x00", "\x1f", "\x7f", "é"):
            with self.subTest(character=ord(char)):
                self.transport.response = {"access_token": TOKEN + char, "expires_in": 7200}
                manager = self.manager()
                with self.assertRaises(InvalidTokenResponse):
                    manager.get_token()
                self.assertFalse(manager.status()["cache_valid"])

    def test_server_rejection_discards_external_message(self):
        self.transport.response = {"errcode": 40013, "errmsg": SECRET + TOKEN}
        manager = self.manager()
        try:
            manager.get_token()
        except TokenRequestFailed as failure:
            rendered = traceback.format_exc()
            self.assertEqual(str(failure), "wechat_token_request_failed")
            self.assertNotIn(SECRET, rendered)
            self.assertNotIn(TOKEN, rendered)
        else:
            self.fail("expected rejection")
        self.assertNotIn("errmsg", json.dumps(manager.status()))

    def test_ip_not_whitelisted_is_a_distinct_diagnosable_failure(self):
        # Official errcode 40164 (calling IP not in the whitelist) must not
        # collapse into the generic token-request failure: the remedy is an
        # operator whitelist change, not new credentials.
        self.transport.response = {"errcode": 40164, "errmsg": SECRET + TOKEN}
        manager = self.manager()
        try:
            manager.get_token()
        except IPNotWhitelisted as failure:
            rendered = traceback.format_exc()
            self.assertEqual(str(failure), "wechat_ip_not_whitelisted")
            self.assertNotIsInstance(failure, TokenRequestFailed)
            self.assertNotIn(SECRET, rendered)
            self.assertNotIn(TOKEN, rendered)
        else:
            self.fail("expected IPNotWhitelisted")
        self.assertFalse(manager.status()["cache_valid"])

    def test_transport_exception_is_fixed_and_not_retained(self):
        self.transport.failure = RuntimeError(SECRET + TOKEN)
        manager = self.manager()
        try:
            manager.get_token()
        except TokenRequestFailed as failure:
            rendered = traceback.format_exc()
            self.assertEqual(str(failure), "wechat_token_request_failed")
            self.assertNotIn(SECRET, rendered)
            self.assertNotIn(TOKEN, rendered)
        else:
            self.fail("expected exception")
        self.assertNotIn(SECRET, json.dumps(manager.status()))

    def test_provider_exception_is_fixed_and_not_retained(self):
        self.provider.side_effect = RuntimeError(SECRET)
        manager = self.manager()
        try:
            manager.get_token()
        except TokenRequestFailed:
            self.assertNotIn(SECRET, traceback.format_exc())
        else:
            self.fail("expected exception")
        self.assertEqual(self.transport.calls, [])

    def test_failed_refresh_cooldown_limits_requests_and_can_recover(self):
        self.transport.failure = TimeoutError(SECRET)
        manager = self.manager()
        with self.assertRaises(TokenRequestFailed):
            manager.get_token()
        for _ in range(10):
            with self.assertRaises(TokenRefreshCooldown):
                manager.get_token()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.provider.call_count, 1)
        self.clock.now += 5
        self.transport.failure = None
        self.assertEqual(manager.get_token(), TOKEN)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(manager.status()["retry_after_seconds"], 0)

    def test_failed_early_refresh_does_not_revive_old_token(self):
        manager = self.manager()
        manager.get_token()
        self.clock.now += 7080
        self.transport.failure = TimeoutError()
        with self.assertRaises(TokenRequestFailed):
            manager.get_token()
        self.assertFalse(manager.status()["cache_valid"])
        self.assertIsNone(manager.status()["seconds_until_expiry"])
        with self.assertRaises(TokenRefreshCooldown):
            manager.get_token()

    def test_late_invalidation_of_old_token_keeps_refreshed_token(self):
        manager = self.manager()
        manager.get_token()
        self.assertTrue(manager.invalidate(TOKEN))
        self.transport.response = {"access_token": TOKEN + "-NEW", "expires_in": 7200}
        manager.get_token()
        self.assertFalse(manager.invalidate(TOKEN))
        self.assertFalse(manager.invalidate(None))
        self.assertEqual(manager.get_token(), TOKEN + "-NEW")
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(manager.status()["invalidations"], 1)

    def test_concurrent_callers_share_one_successful_request(self):
        manager = self.manager()
        started, release = threading.Event(), threading.Event()

        def wait_for_release():
            started.set()
            if not release.wait(5):
                raise RuntimeError("test gate timeout")

        self.transport.before_response = wait_for_release
        with ThreadPoolExecutor(max_workers=12) as pool:
            first = pool.submit(manager.get_token)
            self.assertTrue(started.wait(5))
            waiting = [pool.submit(manager.get_token) for _ in range(11)]
            release.set()
            self.assertEqual(first.result(timeout=5), TOKEN)
            self.assertEqual([future.result(timeout=5) for future in waiting], [TOKEN] * 11)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.provider.call_count, 1)

    def test_concurrent_failure_is_cooled_down_without_refresh_storm(self):
        self.transport.failure = TimeoutError(SECRET)
        manager = self.manager()
        barrier = threading.Barrier(8)

        def attempt():
            barrier.wait(timeout=5)
            try:
                manager.get_token()
            except (TokenRequestFailed, TokenRefreshCooldown) as failure:
                return failure.code
            return "unexpected_success"

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(lambda _: attempt(), range(8)))
        self.assertEqual(codes.count("wechat_token_request_failed"), 1)
        self.assertEqual(codes.count("wechat_token_refresh_cooldown"), 7)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.provider.call_count, 1)

    def test_status_and_manager_repr_do_not_inspect_provider_repr(self):
        class Provider:
            def __call__(self):
                return WechatCredentials(APP_ID, SECRET)

            def __repr__(self):
                raise RuntimeError(SECRET)

        manager = TokenManager(self.transport, Provider(), allow_credentials=True, clock=self.clock)
        manager.get_token()
        serialized = json.dumps(manager.status()) + repr(manager)
        for hidden in (APP_ID, SECRET, TOKEN, "access_token", "app_secret"):
            self.assertNotIn(hidden, serialized)
        self.assertEqual(manager.status()["account_fingerprint"], account_fingerprint(APP_ID))

    def test_forked_child_discards_parent_cache_without_using_inherited_lock(self):
        manager = self.manager()
        manager.get_token()
        manager._pid -= 1
        manager._lock.acquire()
        self.transport.response = {"access_token": TOKEN + "-CHILD", "expires_in": 7200}
        self.assertEqual(manager.get_token(), TOKEN + "-CHILD")
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(manager.status()["fork_resets"], 1)

    def test_status_defaults_missing_expiry_to_none_not_zero(self):
        status = TokenManager(self.transport, self.provider, clock=self.clock).status()
        self.assertIsNone(status["seconds_until_refresh"])
        self.assertIsNone(status["seconds_until_expiry"])
        self.provider.assert_not_called()

    def test_invalid_configuration_has_fixed_error(self):
        for kwargs in ({"allow_credentials": 1}, {"refresh_margin": -1},
                       {"refresh_margin": float("inf")}, {"refresh_margin": 10 ** 1000},
                       {"max_ttl_seconds": 0}, {"max_ttl_seconds": True},
                       {"failure_cooldown": 0}, {"failure_cooldown": 301},
                       {"clock": None}):
            with self.subTest(keys=tuple(kwargs)):
                with self.assertRaises(InvalidTokenConfiguration):
                    TokenManager(self.transport, self.provider, **kwargs)
        with self.assertRaises(InvalidTokenConfiguration):
            TokenManager(self.transport, None)
        self.transport.account_fingerprint = APP_ID
        with self.assertRaises(InvalidTokenConfiguration):
            TokenManager(self.transport, self.provider)

    def test_broken_clock_error_does_not_expose_exception_text(self):
        clock = mock.Mock(side_effect=ValueError(SECRET))
        manager = TokenManager(self.transport, self.provider, allow_credentials=True, clock=clock)
        try:
            manager.get_token()
        except InvalidTokenConfiguration:
            self.assertNotIn(SECRET, traceback.format_exc())
        else:
            self.fail("expected invalid clock")
        self.provider.assert_not_called()


if __name__ == "__main__":
    unittest.main()
