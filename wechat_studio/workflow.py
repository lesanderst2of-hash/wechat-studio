"""Local editorial state machine. The only delivery implementation is persistent mock."""

import base64
import copy
import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import settings
from .editorial import (CHECKLIST, REVIEW_VERSION, content_hash, review_article, validate_article,
                        validate_assets)
from .safety import WorkflowError, canonical, fingerprint, now_iso, reject_symlink_path
from .store import Store


class MockComposer:
    """An explicit offline fixture/import pass, not a claim of live model generation."""

    def compose(self, article):
        return copy.deepcopy(article)


@contextmanager
def process_lock(path, operation):
    import fcntl

    if operation not in ("prepare", "upload", "generation"):
        raise WorkflowError("invalid_lock_operation")
    state = reject_symlink_path(path)
    p = reject_symlink_path(str(state) + "." + operation + ".lock")
    with p.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WorkflowError(operation + "_in_progress") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def upload_lock(path):
    """Compatibility wrapper; both write workflows use the same lock discipline."""
    return process_lock(path, "upload")


class Workflow:
    def __init__(self, state="state/wechat.sqlite3", cfg=None, *, clock=None, adapter=None):
        self.cfg = settings(overrides=cfg)
        self.store = Store(state)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.adapter = adapter
        self._default_adapter = adapter is None

    def close(self):
        self.store.close()

    def day(self):
        return self.clock().astimezone(ZoneInfo(self.cfg["timezone"])).date().isoformat()

    def prepare(self, article, base_dir, output_dir):
        validate_article(article)
        article = copy.deepcopy(article)
        base = Path(base_dir).resolve()
        for asset in article["assets"]:
            p = Path(asset.get("path", ""))
            if p.is_absolute():
                raise WorkflowError("input_asset_must_be_relative")
            target = base / p
            if target.is_symlink() or not target.resolve().is_relative_to(base):
                raise WorkflowError("asset_outside_input")
            asset["path"] = str(target.resolve())
        with process_lock(self.store.path, "prepare"):
            row, created = self.store.create(article, content_hash(article), self.day(),
                                              self.cfg["daily_candidate_limit"])
            if not created and row["state"] not in ("candidate", "drafted"):
                return row
            return self._run_prepare(row, output_dir)

    def retry_prepare(self, aid, output_dir, *, confirmed=False):
        """Explicit recovery of a local failure, never a rejected or submitted draft."""
        if not confirmed:
            raise WorkflowError("explicit_prepare_retry_confirmation_required")
        with process_lock(self.store.path, "prepare"):
            row = self.store.get(aid)
            allowed = {"article_budget_exhausted", "daily_budget_exhausted",
                       "local_generation_failed"}
            if row["state"] != "skipped" or row["reason"] not in allowed:
                raise WorkflowError("prepare_retry_not_allowed")
            if self.store.db.execute("SELECT 1 FROM wc_operations WHERE article_id=? LIMIT 1",
                                     (aid,)).fetchone():
                raise WorkflowError("prepare_retry_not_allowed")
            completed = self.store.db.execute(
                "SELECT 1 FROM wc_costs WHERE article_id=? AND stage='compose_mock' "
                "AND state='complete' LIMIT 1", (aid,)).fetchone()
            state = "drafted" if completed else "candidate"
            row = self.store.change(aid, state, expected="skipped", reason=None,
                                    review=None, approval=None, preview=None, receipt=None)
            return self._run_prepare(row, output_dir)

    def _run_prepare(self, row, output_dir):
        from .rendering import render_article

        article, aid = row["article"], row["id"]
        try:
            # Only mock composition is replayable. Preserve every unresolved old
            # reservation and reserve a bounded new attempt before doing work.
            if self.cfg["mode"] != "mock" or self.cfg["paid_model_enabled"]:
                raise WorkflowError("live_capability_unconfirmed")
            if row["state"] == "candidate":
                reserve = self.store.reserve(aid, self.day(), "compose_mock", .01, self.cfg)
                drafted = MockComposer().compose(article)
                self.store.settle_mock(reserve)
                self.store.change(aid, "drafted", expected="candidate")
            else:
                drafted = copy.deepcopy(article)
            reserve = self.store.reserve(aid, self.day(), "review_rules", .005, self.cfg)
            review = review_article(drafted, drafted["assets"], self.cfg, self.clock(),
                                    [r["article"] for r in self.store.all() if r["id"] != aid])
            self.store.settle_mock(reserve)
            if not review["rule_passed"]:
                return self.store.change(aid, "review_failed", expected="drafted", review=review,
                                         reason="quality_gate")
            preview = render_article(drafted, drafted["assets"], Path(output_dir) / aid)
            preview["hashes"] = {k: hashlib.sha256(Path(v).read_bytes()).hexdigest()
                                  for k, v in preview.items() if k in ("body_html", "preview_html")}
            return self.store.change(aid, "awaiting_approval", expected="drafted",
                                     review=review, preview=preview)
        except WorkflowError as ex:
            return self.store.change(aid, "skipped", reason=ex.code)
        except Exception:
            self.store.change(aid, "skipped", reason="local_generation_failed")
            raise WorkflowError("local_generation_failed") from None

    def approve(self, aid, reviewer, checklist, *, manual_ack=False):
        row = self.store.get(aid)
        if row["state"] != "awaiting_approval":
            raise WorkflowError("not_awaiting_approval")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise WorkflowError("independent_reviewer_required")
        reviewer = reviewer.strip()
        if reviewer.casefold() == row["article"]["author"].strip().casefold():
            raise WorkflowError("independent_reviewer_required")
        if set(checklist) != set(CHECKLIST) or any(v is not True for v in checklist.values()):
            raise WorkflowError("human_checklist_incomplete")
        from .safety import screen_secrets
        screen_secrets(reviewer)
        current_review = self._verify_local(row)
        if current_review["manual_flags"] and not manual_ack:
            raise WorkflowError("manual_review_required")
        approval = {"reviewer": reviewer, "checklist": checklist, "manual_ack": manual_ack,
                    "article_hash": content_hash(row["article"]),
                    "review_hash": fingerprint(current_review), "policy_hash": self._policy_hash(),
                    "preview_hashes": row["preview"]["hashes"], "approved_at": now_iso()}
        return self.store.change(aid, "approved", expected="awaiting_approval", approval=approval,
                                 review=current_review)

    def _policy_hash(self):
        return fingerprint({k: self.cfg[k] for k in (
            "categories", "body_min_chars", "body_max_chars", "max_source_age_days")} | {
                "review_version": REVIEW_VERSION})

    def _verify_local(self, row):
        validate_assets(row["article"]["assets"])
        if content_hash(row["article"]) != row["review"]["article_hash"]:
            raise WorkflowError("article_changed_after_review")
        for k in ("body_html", "preview_html"):
            p = Path(row["preview"][k])
            if p.is_symlink() or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != row["preview"]["hashes"][k]:
                raise WorkflowError("preview_changed_after_review")
        current = review_article(row["article"], row["article"]["assets"], self.cfg,
                                 self.clock(), [r["article"] for r in self.store.all()
                                                if r["id"] != row["id"]])
        if not current["rule_passed"]:
            raise WorkflowError("current_review_failed")
        return current

    def draft_plan(self, aid):
        """Inspect only reviewed local artifacts, without constructing any adapter."""
        row = self.store.get(aid)
        if row["state"] not in ("awaiting_approval", "approved", "draft_uploaded"):
            raise WorkflowError("local_review_required")
        self._verify_local(row)
        article = row["article"]
        return {"id": aid, "state": row["state"], "delivery_state": "local_generated",
                "dry_run": True, "simulation": True, "network_calls": 0,
                "delivery_writes": 0, "paid_calls": 0, "publications": 0, "mass_sends": 0,
                "human_approval_required": row["approval"] is None,
                "upload_enabled": self.cfg["upload_enabled"],
                "title": article["title"], "digest": article["abstract"],
                "article_hash": content_hash(article), "preview_hashes": row["preview"]["hashes"],
                "source_urls": [s["url"] for s in article["sources"]],
                "assets": [{k: a[k] for k in ("id", "role", "sha256", "scope", "license", "license_basis")}
                           for a in article["assets"]],
                "limitations": ["local_checks_are_not_wechat_api_verification",
                                "originality_declaration_is_never_automatic"]}

    def recheck(self, aid):
        """Invalidate an old local approval after a rule change; never touch delivery."""
        with upload_lock(self.store.path):
            row = self.store.get(aid)
            if row["state"] not in ("awaiting_approval", "approved") or self.store.db.execute(
                    "SELECT 1 FROM wc_operations WHERE article_id=? LIMIT 1", (aid,)).fetchone():
                raise WorkflowError("recheck_delivery_history_forbidden")
            current = self._verify_local(row)
            return self.store.change(aid, "awaiting_approval", expected=row["state"],
                                     review=current, approval=None, reason=None)

    def _adapter(self):
        from .adapter import MockWechatAdapter
        from .wechat_api import MockWechatHTTP, WechatAPIAdapter

        if self.adapter is not None and type(self.adapter) not in (MockWechatAdapter, WechatAPIAdapter):
            raise WorkflowError("non_simulated_adapter_forbidden")
        if type(self.adapter) is WechatAPIAdapter and (self.adapter.simulation is not True
                or type(self.adapter.transport) is not MockWechatHTTP):
            raise WorkflowError("non_simulated_adapter_forbidden")
        if self.adapter is None:
            self._default_adapter = True
        backend = self.cfg.get("draft_backend", "mock")
        history = self.store.db.execute("SELECT 1 FROM wc_operations LIMIT 1").fetchone()
        if self._default_adapter:
            binding = self.store.db.execute("SELECT value FROM wc_meta WHERE key='draft_backend'").fetchone()
            recorded = binding[0] if binding else "mock"
            if history and backend != recorded:
                raise WorkflowError("draft_backend_change_requires_new_state")
            if self.adapter is not None:
                cached = "wechat_api_mock" if type(self.adapter) is WechatAPIAdapter else "mock"
                if backend != cached:
                    self.adapter = None
        if self._default_adapter and backend == "wechat_api_mock":
            journal = reject_symlink_path(self.store.path.with_name(self.store.path.name + ".wechat-api.sqlite3"))
            server = reject_symlink_path(self.store.path.with_name(self.store.path.name + ".wechat-api-server.sqlite3"))
            if history and (not journal.is_file() or not server.is_file()):
                raise WorkflowError("mock_remote_history_missing")
            if self.adapter is None:
                from .wechat_api import MockWechatHTTP, WechatAPIAdapter
                self.adapter = WechatAPIAdapter(journal, transport=MockWechatHTTP(server))
            if not history:
                self.store.db.execute("INSERT INTO wc_meta(key,value) VALUES('draft_backend',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (backend,))
            return self.adapter
        if self._default_adapter:
            legacy = self.store.path.parent / "wechat-mock.sqlite3"
            history = self.store.db.execute("SELECT 1 FROM wc_operations LIMIT 1").fetchone()
            path = reject_symlink_path(
                self.store.path.with_name(self.store.path.name + ".mock.sqlite3"))
            binding = self.store.db.execute("SELECT value FROM wc_meta WHERE key='mock_remote'").fetchone()
            if ((legacy.exists() or legacy.is_symlink()) and history
                    and (binding is None or binding[0] != path.name)):
                raise WorkflowError("legacy_mock_reconciliation_required")
            if history and not path.is_file():
                raise WorkflowError("mock_remote_history_missing")
        if self.adapter is None:
            self.adapter = MockWechatAdapter(path)
        if self._default_adapter and not history:
            # Persist the fresh binding before the first operation, allowing an
            # unrelated legacy file to coexist without changing this state's history.
            self.store.db.execute("INSERT INTO wc_meta(key,value) VALUES('mock_remote',?) "
                                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (path.name,))
            self.store.db.execute("INSERT INTO wc_meta(key,value) VALUES('draft_backend','mock') "
                                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        return self.adapter

    def reconcile(self, aid):
        """Read mock delivery history without reopening any content or sending a write."""
        from .adapter import AdapterError

        if self.cfg["mode"] != "mock":
            raise WorkflowError("live_capability_unconfirmed")
        with upload_lock(self.store.path):
            row = self.store.get(aid)
            operations = [dict(r) for r in self.store.db.execute(
                "SELECT * FROM wc_operations WHERE article_id=? ORDER BY updated_at,id", (aid,))]
            results, drafts = [], []
            reason = None
            adapter = None
            if operations:
                try:
                    adapter = self._adapter()
                except (WorkflowError, AdapterError) as error:
                    reason = error.code
                except Exception:
                    reason = "reconciliation_unconfirmed"
            for operation in operations:
                result = {"id": operation["id"], "kind": operation["kind"], "status": "unknown"}
                if adapter is None:
                    result["reason"] = reason
                    results.append(result)
                    continue
                try:
                    found = adapter.find_operation(operation["id"])
                    status = found.get("status") if isinstance(found, dict) else None
                    if status in ("absent", "unknown"):
                        result["status"] = status
                    elif status == "found":
                        receipt = self._checked_mock_receipt(adapter, operation, found.get("receipt"))
                        if receipt is None:
                            result["reason"] = "invalid_reconciliation_receipt"
                        else:
                            result.update(status="found", receipt=receipt)
                            self._record_operation(operation["id"], "complete", receipt)
                            if operation["kind"] == "create_draft":
                                drafts.append(receipt)
                    else:
                        result["reason"] = "invalid_reconciliation_response"
                except (WorkflowError, AdapterError) as error:
                    result["reason"] = error.code
                except Exception:
                    result["reason"] = "reconciliation_unconfirmed"
                if result["status"] == "unknown":
                    self._record_operation(operation["id"], "unknown")
                results.append(result)
            identities = {r["media_id"] for r in drafts}
            confirmed = (len(identities) == 1 and all(
                r["status"] in ("found", "absent") for r in results))
            if confirmed:
                row = self.store.change(aid, "draft_uploaded", expected=row["state"],
                                        receipt=drafts[0], reason=None)
            elif len(identities) > 1:
                reason = "multiple_draft_receipts"
            if not confirmed and row["state"] == "draft_uploaded":
                # Preserve the historical receipt; it no longer proves current state.
                row = self.store.change(aid, "upload_unknown", expected="draft_uploaded",
                                        reason="readback_reconciliation_required")
            return {"id": aid, "state": row["state"], "simulation": True,
                    "confirmed": confirmed, "operations": results,
                    "unresolved": sum(r["status"] != "found" for r in results),
                    "delivery_writes": 0, "receipt": row["receipt"], "reason": reason}

    @staticmethod
    def _checked_mock_receipt(adapter, operation, receipt):
        """Bind a create receipt to both its operation and its persisted draft payload."""
        if not isinstance(receipt, dict) or receipt.get("simulation") is not True:
            return None
        media_id = receipt.get("media_id")
        api_protocol = getattr(adapter, "receipt_protocol", None) == "wechat_api_mock_v1"
        if api_protocol and (receipt.get("receipt_protocol") != "wechat_api_mock_v1"
                             or receipt.get("payload_hash") != operation["payload_hash"]):
            return None
        if operation["kind"] == "create_draft":
            from .readback import compare_draft

            if (receipt.get("status") != "draft_uploaded" or not isinstance(media_id, str)
                    or not re.fullmatch(r"mock-draft-[a-f0-9]{32}", media_id)):
                return None
            draft = adapter.get_draft(media_id)
            if (not isinstance(draft, dict) or draft.get("media_id") != media_id
                    or draft.get("simulation") is not True or draft.get("status") != "draft_uploaded"):
                return None
            expected = operation.get("expected_payload")
            if isinstance(expected, str):
                expected = json.loads(expected)
            if expected is None:
                # A legacy record has no trusted snapshot for normalization. Its
                # raw fingerprint must match exactly; never trust a cached report.
                expected = draft.get("payload")
            if fingerprint(expected) != operation["payload_hash"]:
                return None
            report = compare_draft(expected, draft.get("payload"))
            if not report["matched"]:
                return None
            return {**receipt, "media_id": media_id, "status": "draft_uploaded", "simulation": True,
                    "readback": report}
        if operation["kind"].startswith("media_"):
            if api_protocol:
                if (receipt.get("status") != "media_uploaded" or not isinstance(media_id, str)
                        or not re.fullmatch(r"mock-media-[a-f0-9]{32}", media_id)
                        or not re.fullmatch(r"https://mmbiz\.qpic\.cn/mock/[a-f0-9]{32}/0",
                                            receipt.get("url", ""))
                        or receipt.get("media_id_kind") not in (
                            "wechat_permanent", "local_inline_reference")):
                    return None
                return receipt
            if (receipt.get("status") != "media_uploaded" or not isinstance(media_id, str)
                    or not re.fullmatch(r"mock-media-[a-f0-9]{32}", media_id)
                    or receipt.get("url") != "mock-media://" + media_id.removeprefix("mock-media-")):
                return None
            if not adapter.verify_media_receipt(operation["id"], receipt):
                return None
            return {"media_id": media_id, "url": receipt["url"], "status": "media_uploaded",
                    "simulation": True}
        return None

    @staticmethod
    def _checked_wire_receipt(adapter, operation, receipt):
        """Bind a wire-mode receipt to its operation and its persisted draft payload.

        Mirrors _checked_mock_receipt's binding discipline for the HTTPS
        adapter: the receipt must be a non-simulated wechat_draft_https_v1
        acknowledgement bound to this operation's payload hash, a create must
        re-read its draft and match it, and a media receipt must carry the
        permanent/inline identity validate_wire_media_receipt defines.
        """
        if (not isinstance(receipt, dict) or receipt.get("simulation") is not False
                or receipt.get("receipt_protocol") != "wechat_draft_https_v1"):
            return None
        media_id = receipt.get("media_id")
        if operation["kind"] == "create_draft":
            from .readback import compare_draft

            if (receipt.get("status") != "draft_uploaded" or not isinstance(media_id, str)
                    or not media_id
                    or receipt.get("payload_hash") != operation["payload_hash"]):
                return None
            expected = operation.get("expected_payload")
            if isinstance(expected, str):
                expected = json.loads(expected)
            if expected is None or fingerprint(expected) != operation["payload_hash"]:
                return None
            draft = adapter.get_draft(media_id)
            if (not isinstance(draft, dict) or draft.get("media_id") != media_id
                    or draft.get("simulation") is not False
                    or draft.get("status") != "draft_uploaded"):
                return None
            report = compare_draft(expected, draft.get("payload"))
            if not report["matched"]:
                return None
            return {**receipt, "media_id": media_id, "status": "draft_uploaded",
                    "simulation": False, "readback": report}
        if operation["kind"].startswith("media_"):
            from .wechat_api import _media_url

            if receipt.get("status") != "media_uploaded":
                return None
            url = receipt.get("url")
            if receipt.get("media_id_kind") == "wechat_permanent":
                # Cover role: a permanent material id is mandatory; the URL
                # may be absent, else it must be a WeChat media URL (the API
                # issues those over http as well as https).
                if not isinstance(media_id, str) or not media_id:
                    return None
                if url is not None and not _media_url(url, wire_mode=True):
                    return None
                return receipt
            if receipt.get("media_id_kind") == "local_inline_reference":
                if (media_id is not None
                        or not isinstance(receipt.get("reference_id"), str)
                        or not re.fullmatch(r"local-inline-[a-f0-9]{32}",
                                            receipt["reference_id"])
                        or not _media_url(url, wire_mode=True)):
                    return None
                return receipt
            return None
        return None

    def _record_operation(self, op, state, receipt=None):
        self.store.db.execute("UPDATE wc_operations SET state=?,receipt=COALESCE(?,receipt),updated_at=? WHERE id=?",
                              (state, canonical(receipt) if receipt is not None else None,
                               now_iso(), op))

    def _perform(self, aid, kind, payload, call, *, adapter=None, receipt_checker=None):
        from .adapter import AdapterError, ResultUnknown, TokenExpired, UploadFailure

        digest = fingerprint(payload)
        op = fingerprint({"article_id": aid, "kind": kind, "payload": digest})
        # Inspect legacy history before inserting this new operation, so a new
        # independent state beside an unrelated legacy file remains usable.
        if adapter is None:
            adapter = self._adapter()
        if receipt_checker is None:
            receipt_checker = self._checked_mock_receipt
        operation = {"id": op, "kind": kind, "payload_hash": digest,
                     "expected_payload": payload if kind == "create_draft" else None}

        def checked(receipt):
            try:
                validated = receipt_checker(adapter, operation, receipt)
            except Exception:
                validated = None
            if validated is None:
                self._record_operation(op, "unknown")
                raise ResultUnknown()
            return validated

        with self.store.transaction() as db:
            old = db.execute("SELECT * FROM wc_operations WHERE id=?", (op,)).fetchone()
            if old is None:
                db.execute("INSERT INTO wc_operations(id,article_id,kind,payload_hash,state,updated_at,expected_payload) "
                           "VALUES(?,?,?,?,'pending',?,?)", (op, aid, kind, digest, now_iso(),
                            canonical(payload) if kind == "create_draft" else None))
        if old and old["state"] == "complete":
            return checked(json.loads(old["receipt"]))
        if old is not None:
            try:
                status = adapter.find_operation(op)
            except Exception:
                self._record_operation(op, "unknown")
                raise ResultUnknown() from None
            if status["status"] == "found":
                receipt = checked(status["receipt"])
                self._record_operation(op, "complete", receipt)
                return receipt
            if status["status"] != "absent":
                self._record_operation(op, "unknown")
                raise ResultUnknown()
        with self.store.transaction() as db:
            row = db.execute("SELECT attempts FROM wc_operations WHERE id=?", (op,)).fetchone()
            if row[0] >= self.cfg["budget"]["max_attempts"]:
                raise WorkflowError("upload_retry_limit")
            db.execute("UPDATE wc_operations SET state='executing',attempts=attempts+1,updated_at=? "
                       "WHERE id=?", (now_iso(), op))
        try:
            receipt = call(adapter, op)
        except ResultUnknown:
            self._record_operation(op, "unknown")
            try:
                status = adapter.find_operation(op)
            except Exception:
                # Failure of a read cannot prove that an ambiguous write did not run.
                raise ResultUnknown() from None
            if status["status"] == "found":
                receipt = checked(status["receipt"])
                self._record_operation(op, "complete", receipt)
                return receipt
            raise
        except TokenExpired:
            self._record_operation(op, "token_expired")
            raise
        except UploadFailure:
            self._record_operation(op, "failed")
            # Even an apparent failure is reconciled before any subsequent write attempt.
            try:
                status = adapter.find_operation(op)
            except Exception:
                self._record_operation(op, "unknown")
                raise ResultUnknown() from None
            if status["status"] == "found":
                receipt = checked(status["receipt"])
                self._record_operation(op, "complete", receipt)
                return receipt
            if status["status"] != "absent":
                self._record_operation(op, "unknown")
                raise ResultUnknown() from None
            raise
        except AdapterError:
            self._record_operation(op, "unknown")
            raise
        except Exception:
            self._record_operation(op, "unknown")
            raise ResultUnknown() from None
        receipt = checked(receipt)
        self._record_operation(op, "complete", receipt)
        return receipt

    def upload(self, aid, *, confirmed=False):
        return self._upload_impl(aid, confirmed=confirmed)

    def upload_live(self, aid, live_adapter, *, confirmed=False):
        """Upload through an operator-gated wire adapter (see wechat_live).

        The choreography is upload()'s; only the delivery adapter, its receipt
        discipline and the required non-simulated final receipt differ.
        """
        return self._upload_impl(aid, confirmed=confirmed, live_adapter=live_adapter)

    @staticmethod
    def _require_live_adapter(adapter):
        from .wechat_api import WechatAPIAdapter
        from .wechat_http import WechatHTTPS

        if (type(adapter) is not WechatAPIAdapter or adapter.simulation is not False
                or type(adapter.transport) is not WechatHTTPS
                or adapter.transport.simulation is not False):
            raise WorkflowError("live_adapter_required")

    def _upload_impl(self, aid, *, confirmed=False, live_adapter=None):
        from .adapter import AdapterError, ResultUnknown, TokenExpired

        if not confirmed:
            raise WorkflowError("explicit_upload_confirmation_required")
        if not self.cfg["upload_enabled"]:
            raise WorkflowError("upload_disabled")
        if live_adapter is None:
            if self.cfg["mode"] != "mock":
                raise WorkflowError("live_capability_unconfirmed")
        else:
            self._require_live_adapter(live_adapter)
        if self.store.get(aid)["state"] == "draft_uploaded":
            if live_adapter is None:
                self.reconcile(aid)
            return self.store.get(aid)
        with upload_lock(self.store.path):
            row = self.store.get(aid)
            if row["state"] == "draft_uploaded":
                return row
            if row["state"] not in ("approved", "uploading", "upload_unknown", "upload_failed", "token_expired"):
                raise WorkflowError("approval_required")
            current_review = self._verify_local(row)
            approval = row["approval"]
            if not approval or approval["article_hash"] != content_hash(row["article"]) or approval["review_hash"] != fingerprint(row["review"]):
                raise WorkflowError("approval_stale")
            if approval.get("policy_hash") != self._policy_hash():
                raise WorkflowError("approval_policy_changed")
            if current_review["manual_flags"] and not approval["manual_ack"]:
                raise WorkflowError("manual_review_required")
            # Bind bytes before the first delivery write. Do not re-read a mutable
            # preview after media calls and accidentally approve those later bytes.
            body = reject_symlink_path(row["preview"]["body_html"]).read_bytes()
            if hashlib.sha256(body).hexdigest() != row["preview"]["hashes"]["body_html"]:
                raise WorkflowError("preview_changed_after_review")
            content = body.decode("utf-8")
            encoded_images = {}
            for asset in row["article"]["assets"]:
                image_bytes = reject_symlink_path(asset["path"]).read_bytes()
                if hashlib.sha256(image_bytes).hexdigest() != asset["sha256"]:
                    raise WorkflowError("asset_digest_mismatch")
                encoded_images[asset["id"]] = base64.b64encode(image_bytes).decode("ascii")
            self.store.change(aid, "uploading", expected=row["state"])
            checker = (self._checked_wire_receipt if live_adapter is not None
                       else self._checked_mock_receipt)
            try:
                media = []
                for asset in row["article"]["assets"]:
                    receipt = self._perform(aid, "media_" + asset["id"], asset,
                        lambda adapter, op, asset=asset: adapter.upload_media(asset, op),
                        adapter=live_adapter, receipt_checker=checker)
                    media.append((asset, receipt))
                for asset, receipt in media:
                    encoded = encoded_images[asset["id"]]
                    # Rendering uses a data URI; replace the complete URI, not arbitrary source text.
                    content = re.sub(r"data:image/[A-Za-z0-9.+-]+;base64," + re.escape(encoded),
                                     lambda m, url=receipt["url"]: url, content)
                cover = next(r for a, r in media if a["role"] == "cover")
                article = row["article"]
                payload = {"title": article["title"], "digest": article["abstract"],
                           "content": content, "author": article["author"],
                           "thumb_media_id": cover["media_id"], "show_cover_pic": 1,
                           "need_open_comment": 0, "only_fans_can_comment": 0,
                           "content_source_url": article["sources"][0]["url"]}
                receipt = self._perform(aid, "create_draft", payload,
                    lambda adapter, op: adapter.create_draft(payload, op),
                    adapter=live_adapter, receipt_checker=checker)
                if (receipt.get("status") != "draft_uploaded"
                        or receipt.get("simulation") is not (live_adapter is None)):
                    raise ResultUnknown()
                return self.store.change(aid, "draft_uploaded", expected="uploading", receipt=receipt)
            except TokenExpired:
                return self.store.change(aid, "token_expired", reason="token_expired")
            except ResultUnknown:
                return self.store.change(aid, "upload_unknown", reason="reconcile_before_retry")
            except AdapterError as ex:
                return self.store.change(aid, "upload_failed", reason=ex.code)
            except WorkflowError as ex:
                return self.store.change(aid, "upload_failed", reason=ex.code)

    def status(self):
        return {"mode": self.cfg["mode"], "schedule_enabled": False,
                "draft_backend": self.cfg["draft_backend"],
                "source_network_enabled": self.cfg["source_network_enabled"],
                "paid_model_enabled": self.cfg["paid_model_enabled"],
                "upload_enabled": self.cfg["upload_enabled"], "actual_publications": 0,
                "actual_mass_sends": 0, "candidates": [{k: r[k] for k in (
                    "id", "category", "state", "reason", "review", "preview", "receipt")}
                    for r in self.store.all()], "costs": self.store.costs(),
                "generation_jobs": [dict(r) for r in self.store.db.execute(
                    "SELECT id,topic_id,day,state,reason FROM wc_generation_jobs ORDER BY created_at,id")]}
