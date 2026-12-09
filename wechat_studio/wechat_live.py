"""Operator-gated construction of the real WeChat draft stack.

This module is the only place a command may assemble the HTTPS transport, the
token manager and the wire-mode adapter for a real account. Every gate below is
evaluated before any network-shaped object exists; a refusal is a fixed-code
:class:`~wechat_studio.adapter.AdapterError` and no transport is constructed,
no token is requested and no socket is opened on that path.

The gates, in order:

1. an explicit per-invocation opt-in (``allow_live=True``); there is no
   configuration file, environment variable or profile field that can set it;
2. the operator-supplied connection declaration validates through
   :func:`~wechat_studio.wechat_connection.connection_profile` and names an
   account fingerprint;
3. all four declarations are confirmed, including ``api_contract_confirmed``
   (enforced by :func:`~wechat_studio.wechat_connection.require_capabilities`);
4. every capability the requested operation needs is confirmed in the profile;
   the adapter re-checks the capability for each individual request path on
   every call, so a session can never widen beyond this pre-flight;
5. the credential provider yields credentials whose AppID fingerprint equals
   the declared account fingerprint;
6. the profile caps (``max_write_attempts`` / ``max_query_requests`` /
   ``max_scan_items``) are bound into the adapter from the validated profile
   and enforced there for the whole run.

Construction itself performs no I/O: the HTTPS transport is inert until the
adapter's first gated call, and the token manager only reads credentials when
a token is actually requested. Nothing here publishes, mass-sends, or flips a
profile value; a profile that leaves a draft capability unconfirmed refuses
every draft path for that account.
"""

from .adapter import CapabilityUnconfirmed, InvalidPayload
from .wechat_api import WechatAPIAdapter
from .wechat_connection import connection_profile, require_capabilities
from .wechat_http import WechatHTTPS
from .wechat_tokens import (CredentialAccountMismatch, InvalidCredentials,
                            TokenManager, WechatCredentials, account_fingerprint)

# Capabilities each CLI action exercises end to end. The adapter additionally
# requires "stable_token" for every individual call and re-checks the
# capability mapped from each request path (PATH_CAPABILITY) on every call.
ACTION_CAPABILITIES = {
    "list-drafts": ("stable_token", "draft_list"),
    "get-draft": ("stable_token", "draft_read"),
    "upload-media": ("stable_token",),  # narrowed by asset role below
    "create-draft": ("stable_token", "draft_create", "draft_read", "draft_list"),
    "update-draft": ("stable_token", "draft_update", "draft_read"),
}

_UPLOAD_ROLE_CAPABILITY = {"cover": "cover_upload", "inline": "inline_upload"}


class _VerifiedProvider:
    """Credential callback whose first result was already fingerprint-checked.

    The token manager calls its provider again on every refresh; the first
    call returns the credentials verified during gate 5, later calls delegate
    to the operator's provider so a replaced credential file takes effect.
    The token manager still re-verifies the account fingerprint on each fetch,
    so a delegate result for a different account is refused there as well.
    """

    def __init__(self, provider, credentials):
        self._provider = provider
        self._pending = credentials

    def __call__(self):
        if self._pending is not None:
            credentials, self._pending = self._pending, None
            return credentials
        return self._provider()


def _default_transport(account_fingerprint):
    return WechatHTTPS(account_fingerprint, allow_network=True)


def build_live_adapter(journal_path, profile_value, provider, *, allow_live=False,
                       capabilities=(), transport_factory=None):
    """Assemble the wire-mode adapter only when every gate holds.

    ``transport_factory`` exists so tests can prove a refusal constructs no
    transport; production callers leave it unset and get the real HTTPS
    transport. All refusals raise before the factory is invoked.
    """
    if allow_live is not True:
        raise CapabilityUnconfirmed()
    profile = connection_profile(profile_value, require_account=True)
    require_capabilities(profile, *capabilities)
    if not callable(provider):
        raise InvalidCredentials()
    credentials = provider()
    if not isinstance(credentials, WechatCredentials):
        raise InvalidCredentials()
    if account_fingerprint(credentials.app_id) != profile["account_fingerprint"]:
        raise CredentialAccountMismatch()
    factory = _default_transport if transport_factory is None else transport_factory
    transport = factory(profile["account_fingerprint"])
    manager = TokenManager(transport, _VerifiedProvider(provider, credentials),
                           allow_credentials=True)
    return WechatAPIAdapter(journal_path, transport=transport,
                            token_manager=manager, access_profile=profile)


def action_capabilities(action, asset=None):
    """Capabilities an action needs, narrowed by the upload asset's role."""
    if action not in ACTION_CAPABILITIES:
        raise InvalidPayload()
    required = list(ACTION_CAPABILITIES[action])
    if action == "upload-media":
        role = asset.get("role") if isinstance(asset, dict) else None
        capability = _UPLOAD_ROLE_CAPABILITY.get(role)
        if capability is None:
            raise InvalidPayload()
        required.append(capability)
    return tuple(required)


def run_live_action(action, adapter, *, media_id=None, asset=None, payload=None,
                    operation_id=None, offset=0, count=20):
    """Dispatch one already-gated adapter operation; performs no gate checks."""
    if action == "list-drafts":
        return adapter.list_drafts(offset, count)
    if action == "get-draft":
        if media_id is None:
            raise InvalidPayload()
        return adapter.get_draft(media_id)
    if action == "upload-media":
        if asset is None or operation_id is None:
            raise InvalidPayload()
        return adapter.upload_media(asset, operation_id)
    if action == "create-draft":
        if payload is None or operation_id is None:
            raise InvalidPayload()
        return adapter.create_draft(payload, operation_id)
    if action == "update-draft":
        if media_id is None or payload is None or operation_id is None:
            raise InvalidPayload()
        return adapter.update_draft(media_id, payload, operation_id)
    raise InvalidPayload()
