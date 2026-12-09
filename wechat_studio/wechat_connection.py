"""Non-secret connection declarations; a plan never enables account or network IO."""

import copy
import re

from .adapter import CapabilityUnconfirmed, InvalidPayload
from .safety import screen_secrets


VERSION = "wechat-draft-connection-v1"
CAPABILITIES = ("stable_token", "cover_upload", "inline_upload", "draft_create",
                "draft_update", "draft_read", "draft_list")
DEFAULT_CONNECTION = {
    "version": VERSION,
    "account_fingerprint": None,
    "account_permissions_confirmed": False,
    "api_contract_confirmed": False,
    "network_access_confirmed": False,
    "credential_access_confirmed": False,
    "capabilities": {key: False for key in CAPABILITIES},
    "max_write_attempts": 3,
    "max_query_requests": 50,
    "max_scan_items": 200,
}
PATH_CAPABILITY = {
    "/cgi-bin/stable_token": "stable_token",
    "/cgi-bin/material/add_material": "cover_upload",
    "/cgi-bin/media/uploadimg": "inline_upload",
    "/cgi-bin/draft/add": "draft_create",
    "/cgi-bin/draft/update": "draft_update",
    "/cgi-bin/draft/get": "draft_read",
    "/cgi-bin/draft/batchget": "draft_list",
}


def connection_profile(value=None, *, require_account=False):
    profile = copy.deepcopy(DEFAULT_CONNECTION)
    if value is not None:
        screen_secrets(value)
        if not isinstance(value, dict) or set(value) - set(profile):
            raise InvalidPayload()
        profile.update(copy.deepcopy(value))
    if profile["version"] != VERSION:
        raise InvalidPayload()
    for key in ("account_permissions_confirmed", "api_contract_confirmed",
                "network_access_confirmed", "credential_access_confirmed"):
        if type(profile[key]) is not bool:
            raise InvalidPayload()
    if (not isinstance(profile["capabilities"], dict) or set(profile["capabilities"]) != set(CAPABILITIES)
            or any(type(v) is not bool for v in profile["capabilities"].values())):
        raise InvalidPayload()
    account = profile["account_fingerprint"]
    if account is not None and (not isinstance(account, str) or not re.fullmatch(
            r"wechat-account-[a-f0-9]{64}", account)):
        raise InvalidPayload()
    if require_account and account is None:
        raise CapabilityUnconfirmed()
    if type(profile["max_write_attempts"]) is not int or not 1 <= profile["max_write_attempts"] <= 10:
        raise InvalidPayload()
    for key, maximum in (("max_query_requests", 250), ("max_scan_items", 2000)):
        if type(profile[key]) is not int or not 1 <= profile[key] <= maximum:
            raise InvalidPayload()
    return profile


def require_capabilities(profile, *capabilities):
    if (not profile["account_fingerprint"] or any(profile[k] is not True for k in (
            "account_permissions_confirmed", "api_contract_confirmed", "network_access_confirmed",
            "credential_access_confirmed")) or any(
                key not in CAPABILITIES or profile["capabilities"].get(key) is not True
                for key in capabilities)):
        raise CapabilityUnconfirmed()


def connection_plan(value=None):
    """Describe missing declarations without loading a credential provider or adapter."""
    profile = connection_profile(value)
    missing = [key for key in ("account_permissions_confirmed", "api_contract_confirmed",
                              "network_access_confirmed", "credential_access_confirmed") if not profile[key]]
    if profile["account_fingerprint"] is None:
        missing.insert(0, "account_identity_confirmation")
    missing.extend("permission_" + key for key in CAPABILITIES if not profile["capabilities"][key])
    return {"version": VERSION, "configuration_complete": not missing, "runtime_enabled": False,
            "ready_for_real_drafts": False, "blockers": missing + [
                "current_official_contract_and_account_acceptance_not_verified"],
            "network_calls": 0, "credentials_read": False, "state_mutations": 0,
            "real_uploads": 0, "publications": 0, "mass_sends": 0,
            "max_write_attempts": profile["max_write_attempts"],
            "max_query_requests": profile["max_query_requests"], "max_scan_items": profile["max_scan_items"],
            "unknown_create_resolution": "human_verified_candidate_required_without_acknowledged_id",
            "notes": ["configuration_is_not_proof_of_account_permission",
                      "no_token_secret_cookie_or_raw_appid_in_this_profile",
                      "single_account_journal_cannot_be_reused_for_a_different_account"]}
