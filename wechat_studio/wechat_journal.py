"""Read-only, bounded inspection of one stopped WeChat adapter journal.

No adapter/token construction, network, credential loading, schema migration,
chmod, lock creation, SQLite sidecar creation or recovery is performed. Immutable
SQLite deliberately cannot see a live WAL: any WAL/SHM/rollback sidecar is refused.
A passing local snapshot never verifies remote state or authorizes another write.
"""

from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import urlsplit

from .adapter import AdapterError
from .readback import VERSION as READBACK_VERSION, compare_draft
from .safety import WorkflowError, fingerprint, https_url, reject_symlink_path, screen_secrets
from .wechat_connection import VERSION as CONNECTION_VERSION


VERSION = "wechat-journal-inspection-v1"
_MAX_FILE = 50_000_000
_MAX_ROWS = 10_000
_HASH = re.compile(r"[a-f0-9]{64}")
_ACCOUNT = re.compile(r"wechat-account-[a-f0-9]{64}")
_KINDS = frozenset({"create", "update", "cover", "inline"})
_STATES = frozenset({"not_dispatched", "executing", "verifying", "unknown", "committed",
                     "failed", "token_expired", "rejected"})
_AMBIGUOUS = frozenset({"executing", "verifying", "unknown", "rejected"})
_FIELDS = frozenset({"title", "digest", "content", "author", "thumb_media_id", "show_cover_pic",
                     "need_open_comment", "only_fans_can_comment", "content_source_url"})
_SCHEMA = {
    "wc_api_meta": [("key", "TEXT", 0, None, 1), ("value", "TEXT", 1, None, 0)],
    "wc_api_operations": [("operation_id", "TEXT", 0, None, 1), ("kind", "TEXT", 1, None, 0),
        ("payload_hash", "TEXT", 1, None, 0), ("payload", "TEXT", 1, None, 0),
        ("target", "TEXT", 0, None, 0), ("state", "TEXT", 1, None, 0),
        ("before_snapshot", "TEXT", 0, None, 0), ("receipt", "TEXT", 0, None, 0),
        ("attempts", "INTEGER", 1, "0", 0)],
    "wc_api_media": [("operation_id", "TEXT", 0, None, 1), ("kind", "TEXT", 1, None, 0),
                     ("receipt", "TEXT", 1, None, 0)],
}


def _error(code):
    raise WorkflowError(code) from None


def _hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _id(value, mode, *, operation=False):
    pattern = r"[A-Za-z0-9_.:-]{1,200}" if operation or mode == "mock" else r"[A-Za-z0-9_=.+:/-]{1,512}"
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None and "://" not in value


def _signature(path):
    try:
        reject_symlink_path(path)
        value = path.lstat()
        if not stat.S_ISREG(value.st_mode) or not 0 < value.st_size <= _MAX_FILE:
            _error("journal_file_invalid")
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
                value.st_ctime_ns, stat.S_IMODE(value.st_mode))
    except FileNotFoundError:
        _error("journal_missing")
    except WorkflowError:
        raise
    except (OSError, ValueError, TypeError):
        _error("journal_file_invalid")


def _sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        try:
            value = sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            _error("journal_sidecar_unreadable")
        if stat.S_ISLNK(value.st_mode):
            _error("journal_sidecar_symlink")
        _error("journal_checkpoint_required")


@contextmanager
def _existing_lock(path):
    lock = Path(str(path) + ".api.lock")
    handle = None
    try:
        try:
            before = lock.lstat()
        except FileNotFoundError:
            yield False
            return
        if not stat.S_ISREG(before.st_mode):
            _error("journal_lock_invalid")
        descriptor = os.open(lock, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        handle = os.fdopen(descriptor, "rb")
        current = os.fstat(handle.fileno())
        if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
            _error("journal_changed")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            _error("journal_writer_active")
        yield True
        after = lock.lstat()
        if (after.st_dev, after.st_ino) != (current.st_dev, current.st_ino):
            _error("journal_changed")
    except WorkflowError:
        raise
    except (OSError, ValueError):
        _error("journal_lock_invalid")
    finally:
        if handle is not None:
            handle.close()


def _json(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_000_000:
        raise ValueError()

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def constant(_):
        raise ValueError()

    result = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    pending = [(result, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 16:
            raise ValueError()
        if isinstance(item, dict):
            if any(re.sub(r"[_-]", "", key).lower() in {
                    "token", "accesstoken", "refreshtoken", "secret", "appsecret",
                    "clientsecret", "apikey", "password", "authorization", "cookie", "credentials"}
                   for key in item):
                raise ValueError()
            pending.extend((value, depth + 1) for value in item.values())
        elif isinstance(item, list):
            pending.extend((value, depth + 1) for value in item)
    screen_secrets(result)
    fingerprint(result)  # Also refuses decoded non-finite numbers and malformed Unicode.
    return result


def _schema(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != 0 or db.execute("PRAGMA application_id").fetchone()[0] != 0:
        _error("journal_schema_unsupported")
    objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master").fetchall()
    tables = {row[1] for row in objects if row[0] == "table"}
    if tables != set(_SCHEMA):
        _error("journal_schema_unsupported")
    for kind, name, table, sql in objects:
        if kind == "table":
            continue
        if kind != "index" or sql is not None or not name.startswith("sqlite_autoindex_") or table not in tables:
            _error("journal_schema_unsupported")
    legacy = False
    for table, wanted in _SCHEMA.items():
        actual = [tuple(row[1:]) for row in db.execute("PRAGMA table_info(" + table + ")")]
        if table == "wc_api_operations" and actual == wanted[:-1]:
            legacy = True
        elif actual != wanted:
            _error("journal_schema_unsupported")
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        _error("journal_corrupt")
    for table in tables:
        if db.execute("SELECT count(*) FROM " + table).fetchone()[0] > _MAX_ROWS:
            _error("journal_size_limit")
    return legacy


def _snapshot(value, row, mode, account, issues):
    kind, attempted = row["kind"], row.get("attempts")
    if value is None:
        if row["state"] != "not_dispatched" or attempted not in (0, None):
            issues.append("snapshot_missing")
        return
    if not isinstance(value, dict):
        issues.append("snapshot_invalid")
        return
    if kind in {"cover", "inline"}:
        if value:
            issues.append("media_snapshot_invalid")
        return
    if mode == "https":
        keys = {"version", "ids", "account_fingerprint"}
        if kind == "update":
            keys |= {"before_hash", "before_normalized_hash", "before_normalization_version"}
        ids = value.get("ids")
        if (set(value) != keys or value.get("version") != "wechat-id-snapshot-v1"
                or value.get("account_fingerprint") != account or not isinstance(ids, list)
                or len(ids) > 2000 or any(not _id(mid, mode) for mid in ids)
                or len(set(ids)) != len(ids)):
            issues.append("snapshot_invalid")
        elif kind == "update" and (ids != [row["target"]]
                or not _hash(value.get("before_hash")) or not _hash(value.get("before_normalized_hash"))
                or value.get("before_normalization_version") != READBACK_VERSION):
            issues.append("update_baseline_unverifiable")
    else:
        prefix = READBACK_VERSION + ":"
        if (len(value) > 2000 or any(not _id(mid, mode) or not isinstance(hashed, str)
                or not hashed.startswith(prefix) or not _hash(hashed[len(prefix):])
                for mid, hashed in value.items())):
            issues.append("snapshot_version_unverifiable")


def _readback(report, payload, issues):
    if (not isinstance(report, dict) or set(report) != {"version", "matched", "differences", "drift", "hashes", "statistics"}
            or report.get("version") != READBACK_VERSION or report.get("matched") is not True
            or report.get("differences") != []):
        issues.append("readback_report_invalid")
        return
    # Drift is informational only, shaped as readback.compare_draft emits
    # it: at most one send-only-flag entry (bound to the payload's flag) and
    # at most one external-anchors entry (its sent-side count bound to the
    # payload's own unwrapped-anchor count; the observed count describes
    # the server payload and cannot be re-derived offline).
    drift = report.get("drift")
    if not isinstance(drift, list) or len(drift) > 2:
        issues.append("readback_report_invalid")
        return
    flag_entries = [entry for entry in drift
                    if isinstance(entry, dict) and entry.get("field") == "show_cover_pic"]
    link_entries = [entry for entry in drift
                    if isinstance(entry, dict) and entry.get("field") == "links"]
    if (len(flag_entries) + len(link_entries) != len(drift)
            or len(flag_entries) > 1 or len(link_entries) > 1
            or (flag_entries and link_entries
                and drift.index(flag_entries[0]) > drift.index(link_entries[0]))):
        issues.append("readback_report_invalid")
        return
    if flag_entries:
        entry = flag_entries[0]
        if (set(entry) != {"field", "reason", "expected", "observed"}
                or entry["reason"] != "value_changed"
                or type(entry["expected"]) is not int or entry["expected"] not in (0, 1)
                or type(entry["observed"]) is not int or entry["observed"] not in (0, 1)
                or entry["expected"] == entry["observed"]
                or entry["expected"] != payload.get("show_cover_pic")):
            issues.append("readback_report_invalid")
            return
    # Recompute the report against the payload with any drifted flag applied;
    # the stored drift and hashes must reproduce exactly (the links entry's
    # observed count aside — it is not locally derivable, see above).
    observed = dict(payload)
    if flag_entries:
        observed["show_cover_pic"] = flag_entries[0]["observed"]
    expected = compare_draft(payload, observed)
    if not expected["matched"]:
        issues.append("readback_report_invalid")
        return
    recomputed_links = [entry for entry in expected["drift"]
                        if entry["field"] == "links"]
    if link_entries:
        entry = link_entries[0]
        if (set(entry) != {"field", "reason", "expected", "observed"}
                or entry["reason"] != "external_anchors_unwrapped"
                or type(entry["expected"]) is not int or entry["expected"] < 1
                or type(entry["observed"]) is not int or entry["observed"] < 0
                or len(recomputed_links) != 1
                or entry["expected"] != recomputed_links[0]["expected"]):
            issues.append("readback_report_invalid")
            return
    elif recomputed_links:
        issues.append("readback_report_invalid")
        return
    canonical_drift = [dict(entry, observed=recomputed_links[0]["observed"])
                       if link_entries and entry is link_entries[0] else entry
                       for entry in drift]
    if canonical_drift != expected["drift"]:
        issues.append("readback_report_invalid")
        return
    hashes = report.get("hashes")
    if (not isinstance(hashes, dict) or set(hashes) != set(expected["hashes"])
            or any(not _hash(value) for value in hashes.values())
            or any(hashes.get(key) != expected["hashes"][key]
                   for key in expected["hashes"] if key != "observed_raw")):
        issues.append("readback_hash_mismatch")
    stats = report.get("statistics")
    if (not isinstance(stats, dict) or set(stats) != {"expected", "observed"}
            or stats.get("expected") != expected["statistics"]["expected"]
            or not isinstance(stats.get("observed"), dict)
            or set(stats["observed"]) != {"blocks", "images", "links", "body_chars"}
            or any(type(value) is not int or not 0 <= value <= 1_000_000 for value in stats["observed"].values())):
        issues.append("readback_statistics_invalid")


def _receipt(value, payload, snapshot, row, mode, account, issues, limitations):
    if not isinstance(value, dict):
        issues.append("receipt_invalid")
        return False
    protocol = "wechat_draft_https_v1" if mode == "https" else "wechat_api_mock_v1"
    if (value.get("simulation") is not (mode == "mock") or value.get("receipt_protocol") != protocol
            or mode == "https" and value.get("account_fingerprint") != account
            or mode == "mock" and "account_fingerprint" in value):
        issues.append("receipt_binding_mismatch")
    kind = row["kind"]
    if kind in {"create", "update"}:
        mid = value.get("media_id")
        if not _id(mid, mode) or value.get("status") != "draft_uploaded":
            issues.append("receipt_identity_invalid")
        if value.get("payload_hash") != fingerprint(payload):
            issues.append("receipt_payload_hash_mismatch")
        if kind == "update" and mid != row["target"]:
            issues.append("receipt_update_target_mismatch")
        if kind == "create" and isinstance(snapshot, dict):
            old = snapshot.get("ids", []) if mode == "https" else snapshot
            if mid in old:
                issues.append("create_ack_preexisting_id")
        if "readback" in value:
            _readback(value["readback"], payload, issues)
        elif row["state"] == "committed":
            issues.append("committed_readback_missing")
        confirmation = value.get("human_confirmation")
        if value.get("reconciled_by") == "human_verified_existing_draft":
            if (not isinstance(confirmation, dict) or set(confirmation) != {"reviewer", "expected_payload_hash", "confirmed_at"}
                    or not isinstance(confirmation.get("reviewer"), str) or not confirmation["reviewer"].strip()
                    or confirmation.get("expected_payload_hash") != row["payload_hash"]):
                issues.append("human_confirmation_invalid")
            else:
                try:
                    timestamp = datetime.fromisoformat(confirmation["confirmed_at"])
                    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                        raise ValueError()
                except (ValueError, TypeError, OverflowError):
                    issues.append("human_confirmation_time_invalid")
        return _id(mid, mode)
    if (value.get("status") != "media_uploaded" or not _hash(value.get("payload_hash"))
            or value.get("media_id_kind") != ("wechat_permanent" if kind == "cover" else "local_inline_reference")):
        issues.append("media_receipt_invalid")
    if kind == "cover":
        acknowledged = _id(value.get("media_id"), mode)
        if not acknowledged:
            issues.append("media_receipt_identity_invalid")
    elif mode == "https":
        acknowledged = value.get("media_id") is None and isinstance(value.get("reference_id"), str) and re.fullmatch(
            r"local-inline-[a-f0-9]{32}", value["reference_id"]) is not None
        if not acknowledged:
            issues.append("inline_reference_invalid")
    else:
        acknowledged = _id(value.get("media_id"), mode)
        if not acknowledged:
            issues.append("media_receipt_identity_invalid")
    url = value.get("url")
    if not (kind == "cover" and mode == "https" and url is None):
        try:
            https_url(url)
            if urlsplit(url).hostname not in {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"}:
                raise ValueError()
        except (WorkflowError, TypeError, ValueError):
            issues.append("media_receipt_url_invalid")
    if mode == "https":
        from .wechat_api import MEDIA_BINDING_VERSION, validate_wire_media_receipt

        if value.get("media_binding_version") != "wechat-asset-metadata-v1":
            issues.append("legacy_media_binding_unverifiable")
        elif value.get("payload_hash") != fingerprint(payload):
            issues.append("media_metadata_hash_mismatch")
        if value.get("media_binding_version") == MEDIA_BINDING_VERSION:
            try:
                validate_wire_media_receipt(row, value, account_fingerprint=account)
            except AdapterError:
                issues.append("media_receipt_binding_invalid")
    else:
        limitations.add("legacy_mock_media_path_hash_not_recomputable")
    return bool(acknowledged)


def _inspect(meta, operations, media, expected_account, legacy, locked):
    global_issues, limitations = [], {"local_snapshot_cannot_prove_remote_state"}
    mode, account = meta.get("mode"), meta.get("server")
    if mode not in {"mock", "https"}:
        global_issues.append("journal_mode_invalid")
        mode = "invalid"
    wanted = {"server", "mode", "contract"} if mode == "https" else {"server", "mode"}
    if set(meta) != wanted:
        global_issues.append("journal_metadata_invalid")
    if mode == "https":
        if not isinstance(account, str) or _ACCOUNT.fullmatch(account) is None:
            global_issues.append("journal_account_invalid")
        if meta.get("contract") != CONNECTION_VERSION:
            global_issues.append("journal_contract_unrecognized")
    elif not _id(account, "mock"):
        global_issues.append("journal_server_identity_invalid")
    if expected_account is not None and (mode != "https" or expected_account != account):
        global_issues.append("journal_expected_account_mismatch")
    if legacy:
        global_issues.append("legacy_attempt_counts_unavailable")
    if not locked:
        limitations.add("unlocked_offline_snapshot_only")
    media_map, media_seen = {}, set()
    for item in media:
        op = item["operation_id"]
        if not _id(op, "mock", operation=True) or op in media_map:
            global_issues.append("media_table_invalid")
        media_map[op] = item
    result, pending, ambiguous = [], 0, 0
    for row in operations:
        issues, kind, state = [], row["kind"], row["state"]
        op = row["operation_id"]
        reference = "op-" + hashlib.sha256(str(op).encode("utf-8", "replace")).hexdigest()[:20]
        if not _id(op, "mock", operation=True):
            issues.append("operation_identity_invalid")
        if kind not in _KINDS:
            issues.append("operation_kind_invalid")
        if state not in _STATES or mode == "mock" and state == "rejected":
            issues.append("operation_state_invalid")
        attempts = row.get("attempts")
        if not legacy and (type(attempts) is not int or not 0 <= attempts <= 10
                or attempts == 0 and state not in {"not_dispatched"}):
            issues.append("operation_attempts_invalid")
        if state != "committed":
            pending += 1
        if state in _AMBIGUOUS:
            ambiguous += 1
        acknowledged = False
        try:
            payload = _json(row["payload"])
            if not isinstance(payload, dict) or not _hash(row["payload_hash"]) or fingerprint(
                    {"payload": payload, "target": row["target"]}) != row["payload_hash"]:
                issues.append("operation_payload_hash_mismatch")
            if (kind == "update" and not _id(row["target"], mode)
                    or kind != "update" and row["target"] is not None):
                issues.append("operation_target_invalid")
            if kind in {"create", "update"}:
                if set(payload) != _FIELDS or not compare_draft(payload, payload)["matched"]:
                    issues.append("draft_payload_invalid")
            elif kind in {"cover", "inline"}:
                if (payload.get("role") != kind or payload.get("scope") != "wechat"
                        or not _hash(payload.get("sha256")) or "path" in payload
                        or not isinstance(payload.get("license_basis"), str) or not payload["license_basis"].strip()
                        or not isinstance(payload.get("owner"), str) or not payload["owner"].strip()
                        or payload.get("license") not in {"self_created", "explicit_permission", "CC0", "CC-BY-4.0"}):
                    issues.append("media_payload_invalid")
            snapshot = _json(row["before_snapshot"]) if row["before_snapshot"] is not None else None
            _snapshot(snapshot, row, mode, account, issues)
            receipt = _json(row["receipt"]) if row["receipt"] is not None else None
            if receipt is not None:
                acknowledged = _receipt(receipt, payload, snapshot, row, mode, account, issues, limitations)
                if state in {"not_dispatched", "executing", "failed", "token_expired", "rejected"}:
                    issues.append("receipt_state_inconsistent")
            elif state in {"committed", "verifying"}:
                issues.append("receipt_missing")
            saved_media = media_map.get(op)
            if kind in {"cover", "inline"} and state == "committed":
                media_seen.add(op)
                if (saved_media is None or saved_media["kind"] != kind or _json(saved_media["receipt"]) != receipt):
                    issues.append("media_table_receipt_mismatch")
            elif saved_media is not None:
                media_seen.add(op)
                issues.append("unexpected_media_table_row")
        except (WorkflowError, ValueError, TypeError, KeyError, RecursionError, UnicodeError):
            issues.append("operation_record_invalid")
        result.append({"operation_ref": reference, "kind": kind if kind in _KINDS else "invalid",
                       "state": state if state in _STATES else "invalid", "attempts": attempts if type(attempts) is int else None,
                       "acknowledged_id": bool(acknowledged), "issue_codes": sorted(set(issues))})
    if set(media_map) != media_seen:
        global_issues.append("orphan_media_table_rows")
    valid = not global_issues and not any(item["issue_codes"] for item in result)
    return {"version": VERSION, "history_valid": valid, "mode": mode,
            "operation_count": len(result), "valid_operation_count": sum(not item["issue_codes"] for item in result),
            "pending_operation_count": pending, "ambiguous_operation_count": ambiguous,
            "media_record_count": len(media), "operations": result,
            "issue_codes": sorted(set(global_issues)), "limitations": sorted(limitations),
            "snapshot_lock_present": locked, "network_calls": 0, "credentials_read": False,
            "state_mutations": 0, "remote_state_verified": False, "safe_for_new_writes": False}


def inspect_journal(path, expected_account=None):
    """Inspect immutable local history, returning only counts, hashes and fixed codes."""
    if expected_account is not None and (not isinstance(expected_account, str)
            or _ACCOUNT.fullmatch(expected_account) is None):
        _error("journal_expected_account_invalid")
    try:
        value = reject_symlink_path(path)
    except (WorkflowError, TypeError, ValueError, OSError):
        _error("journal_path_invalid")
    before = _signature(value)
    _sidecars(value)
    with _existing_lock(value) as locked:
        if _signature(value) != before:
            _error("journal_changed")
        _sidecars(value)
        db = None
        try:
            db = sqlite3.connect(value.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
            legacy = _schema(db)
            meta = dict(db.execute("SELECT key,value FROM wc_api_meta"))
            names = [row[1] for row in db.execute("PRAGMA table_info(wc_api_operations)")]
            operations = [dict(zip(names, row)) for row in db.execute("SELECT * FROM wc_api_operations ORDER BY operation_id")]
            media = [dict(zip(("operation_id", "kind", "receipt"), row)) for row in db.execute(
                "SELECT operation_id,kind,receipt FROM wc_api_media")]
            result = _inspect(meta, operations, media, expected_account, legacy, locked)
        except WorkflowError:
            raise
        except (sqlite3.Error, OSError, ValueError, TypeError, RecursionError, UnicodeError):
            _error("journal_read_failed")
        finally:
            if db is not None:
                db.close()
        _sidecars(value)
        if _signature(value) != before:
            _error("journal_changed")
    return result
