"""Read-only local inspection. A mock receipt never becomes a live readiness proof."""

import importlib.resources
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

from .config import DEFAULTS, settings
from .safety import WorkflowError, canonical, fingerprint, now_iso, reject_symlink_path

TARGETS = ("local", "wechat-draft", "automated")


def _resource_json(resource):
    data = resource.read_bytes()
    if not data or len(data) > 1_000_000:
        raise ValueError("resource size")
    return json.loads(data.decode("utf-8"))


def _packaged_fixtures():
    root = importlib.resources.files("wechat_studio").joinpath("resources")
    result = {}
    try:
        article = _resource_json(root.joinpath("demo", "article.json"))
        result["packaged_demo"] = isinstance(article, dict) and bool(article.get("sections"))
    except (OSError, ValueError, TypeError):
        result["packaged_demo"] = False
    try:
        collection = root.joinpath("collection")
        sources = _resource_json(collection.joinpath("sources.json"))
        manifest = _resource_json(collection.joinpath("manifest.json"))
        valid = isinstance(sources, list) and bool(sources) and isinstance(manifest, dict) and bool(manifest)
        if valid:
            valid = len(manifest) <= 20 and all(
                isinstance(source, dict) and source.get("url") in manifest for source in sources)
            for entry in manifest.values():
                name = entry.get("path") if isinstance(entry, dict) else None
                if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", name)
                        or name.startswith("/") or any(p in ("", ".", "..") for p in name.split("/"))):
                    valid = False
                    break
                data = collection.joinpath(*name.split("/")).read_bytes()
                if not data or len(data) > 1_000_000:
                    valid = False
        result["packaged_collection"] = bool(valid)
    except (OSError, ValueError, TypeError):
        result["packaged_collection"] = False
    try:
        composition = _resource_json(root.joinpath("composition", "ollama.json"))
        result["packaged_composition"] = (isinstance(composition, dict) and all(
            isinstance(composition.get(k), dict) and composition[k]
            for k in ("topic", "evidence_hashes", "writer_response", "reviewer_response")))
    except (OSError, ValueError, TypeError):
        result["packaged_composition"] = False
    try:
        license_data = root.joinpath("licenses", "WorkBuddy-MIT.txt").read_bytes()
        notice = root.joinpath("licenses", "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        result["packaged_upstream_license"] = (
            hashlib.sha256(license_data).hexdigest() ==
            "997f280b0baa4b3f7bc2bd74eae9402d5bde7979ac8990b9939643d5303c24a2"
            and "cba04015d50bf25051db771f967cfd3b20650de6" in notice
            and "join_lines" in notice)
    except (OSError, ValueError, TypeError):
        result["packaged_upstream_license"] = False
    return result


@contextmanager
def _read_database(path, required_tables):
    """Never instantiate an adapter: constructors would create missing history."""
    path = reject_symlink_path(path)
    if not path.is_file() or not os.access(path, os.R_OK):
        raise WorkflowError("mock_remote_history_missing")
    wal = reject_symlink_path(str(path) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise WorkflowError("state_snapshot_requires_checkpoint")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    try:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required_tables <= names or any(n not in required_tables and not n.startswith("sqlite_") for n in names):
            raise WorkflowError("mock_history_schema_invalid")
        yield db
    finally:
        db.close()


def _api_history(path, operations):
    journal = path.with_name(path.name + ".wechat-api.sqlite3")
    server = path.with_name(path.name + ".wechat-api-server.sqlite3")
    with _read_database(journal, {"wc_api_meta", "wc_api_operations", "wc_api_media"}) as records:
        with _read_database(server, {"mock_api_meta", "mock_api_media", "mock_api_drafts"}) as remote:
            bound = records.execute("SELECT value FROM wc_api_meta WHERE key='server'").fetchone()
            identity = remote.execute("SELECT value FROM mock_api_meta WHERE key='identity'").fetchone()
            if (not bound or not identity or not isinstance(bound[0], str)
                    or not re.fullmatch(r"[a-f0-9]{32}", bound[0]) or bound[0] != identity[0]):
                raise WorkflowError("mock_server_identity_mismatch")
            pending = 0
            for operation in operations:
                if operation["kind"] != "create_draft" and not operation["kind"].startswith("media_"):
                    raise WorkflowError("mock_operation_history_invalid")
                row = records.execute("SELECT * FROM wc_api_operations WHERE operation_id=?",
                                      (operation["id"],)).fetchone()
                if row is None:
                    raise WorkflowError("mock_operation_history_missing")
                expected = {"create"} if operation["kind"] == "create_draft" else {"cover", "inline"}
                if (row["kind"] not in expected or row["state"] not in {
                        "committed", "not_dispatched", "failed", "token_expired", "executing", "verifying", "unknown"}
                        or row["payload_hash"] != fingerprint({
                        "payload": json.loads(row["payload"]), "target": row["target"]})):
                    raise WorkflowError("mock_operation_history_invalid")
                if row["state"] != "committed":
                    if operation["state"] == "complete":
                        raise WorkflowError("mock_receipt_history_invalid")
                    pending += 1
                    continue
                receipt = json.loads(row["receipt"])
                if (not isinstance(receipt, dict) or receipt.get("simulation") is not True
                        or receipt.get("receipt_protocol") != "wechat_api_mock_v1"):
                    raise WorkflowError("mock_receipt_history_invalid")
                if operation["state"] == "complete" and canonical(receipt) != canonical(json.loads(operation["receipt"])):
                    raise WorkflowError("mock_receipt_history_invalid")
                if row["kind"] == "create":
                    from .readback import compare_draft
                    found = remote.execute("SELECT article FROM mock_api_drafts WHERE media_id=?",
                                           (receipt.get("media_id"),)).fetchone()
                    expected_payload = json.loads(row["payload"])
                    if operation["payload_hash"] != fingerprint(expected_payload):
                        raise WorkflowError("mock_operation_history_invalid")
                    snapshot = operation.get("expected_payload")
                    if snapshot is not None and fingerprint(json.loads(snapshot)) != operation["payload_hash"]:
                        raise WorkflowError("mock_operation_history_invalid")
                    if found and not compare_draft(expected_payload, json.loads(found[0]))["matched"]:
                        raise WorkflowError("mock_receipt_readback_invalid")
                else:
                    saved = records.execute("SELECT receipt FROM wc_api_media WHERE operation_id=?",
                                            (operation["id"],)).fetchone()
                    if not saved or canonical(json.loads(saved[0])) != canonical(receipt):
                        raise WorkflowError("mock_media_history_missing")
                    payload = json.loads(row["payload"])
                    found = remote.execute("SELECT 1 FROM mock_api_media WHERE kind=? AND url=? AND sha256=?",
                                           (row["kind"], receipt.get("url"), payload.get("sha256"))).fetchone()
                if not found:
                    raise WorkflowError("mock_server_history_missing")
            return pending


def inspect_readiness(config_path=None, state="state/wechat.sqlite3", *, target="local"):
    if target not in TARGETS:
        raise WorkflowError("invalid_readiness_target")
    checks = []

    def add(code, status, scope, detail, action=None):
        row = {"code": code, "status": status, "scope": scope, "detail": detail}
        if action:
            row["action"] = action
        checks.append(row)

    try:
        cfg = settings(config_path)
        add("config", "pass", "local", "配置有效；当前仅支持模拟运行。")
    except WorkflowError as ex:
        cfg = DEFAULTS
        add("config", "blocked", "local", ex.code, "修正配置；不能通过打开 live 开关补齐接口实现。")
    add("python", "pass" if sys.version_info >= (3, 11) else "blocked", "local",
        ".".join(map(str, sys.version_info[:3])))
    add("process_locks", "pass" if os.name == "posix" else "blocked", "local",
        "当前进程锁要求 macOS/Linux 的 fcntl。")
    add("sqlite_runtime", "pass" if sqlite3.sqlite_version_info >= (3, 24, 0) else "blocked",
        "local", sqlite3.sqlite_version)
    descriptions = {"packaged_demo": "安装包内的示例稿必须可读取，不依赖开发机仓库路径。",
                    "packaged_collection": "安装包须包含采集配置、清单及其引用的所有录制源响应。",
                    "packaged_composition": "安装包须包含选题、证据绑定、writer及独立reviewer录制响应。",
                    "packaged_upstream_license": "安装包须保留固定上游版权、完整MIT许可证及本地复用声明。"}
    for code, valid in _packaged_fixtures().items():
        add(code, "pass" if valid else "blocked", "local", descriptions[code])
    add("local_composition", "pass", "local", "已实现任意选题的结构化写作及独立审核接入；默认本地响应文件模拟，不调用真实模型。")

    path = Path(state).expanduser().absolute()
    location_ok = True
    try:
        reject_symlink_path(path)
    except WorkflowError:
        location_ok = False
    if location_ok:
        ancestor = path.parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        location_ok = ancestor.is_dir() and os.access(ancestor, os.W_OK | os.X_OK)
        if path.exists():
            location_ok = location_ok and path.is_file() and os.access(path, os.R_OK | os.W_OK)
    add("state_location", "pass" if location_ok else "blocked", "local",
        "检查路径、链接和可写性；不会创建目录、改权限或打开写连接。")

    if location_ok and path.is_file():
        db = None
        try:
            wal = reject_symlink_path(str(path) + "-wal")
            if wal.exists() and wal.stat().st_size:
                raise WorkflowError("state_snapshot_requires_checkpoint")
            # Immutable is safe only after rejecting pending WAL data. It prevents
            # SQLite creating sidecars during a supposedly read-only inspection.
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(not n.startswith(("wc_", "sqlite_")) for n in names):
                raise WorkflowError("foreign_database_refused")
            schema = db.execute("SELECT value FROM wc_meta WHERE key='schema'").fetchone()
            if not schema or schema[0] != "1":
                raise WorkflowError("unknown_schema")
            add("state_schema", "pass", "local", "现有独立状态库版本受支持；仅做只读查询。")
            stuck = db.execute("SELECT count(*) FROM wc_candidates WHERE state IN "
                               "('candidate','drafted','uploading','upload_unknown')").fetchone()[0]
            add("pending_recovery", "warning" if stuck else "pass", "local",
                f"需恢复或对账的本地任务：{stuck}。", "prepare 可恢复中断；上传不明必须先核对操作回执。")
            db.row_factory = sqlite3.Row
            operations = [dict(r) for r in db.execute("SELECT * FROM wc_operations")]
            bound_backend = db.execute("SELECT value FROM wc_meta WHERE key='draft_backend'").fetchone()
            recorded = bound_backend[0] if bound_backend else ("mock" if operations else None)
            backend = cfg.get("draft_backend", "mock")
            binding_ok = recorded is None or recorded == backend
            add("draft_backend_binding", "pass" if binding_ok else "blocked", "local",
                "配置后端与状态库已有绑定一致，或尚未建立上传绑定。" if binding_ok else
                "配置后端与状态库历史绑定不一致；不读取其他后端替代既有回执。",
                "保留原状态与历史，使用原后端核对；不同后端使用独立的新状态路径。")
            if binding_ok and backend == "wechat_api_mock":
                journal = path.with_name(path.name + ".wechat-api.sqlite3")
                server = path.with_name(path.name + ".wechat-api-server.sqlite3")
                if operations or bound_backend or journal.exists() or server.exists() or journal.is_symlink() or server.is_symlink():
                    try:
                        pending = _api_history(path, operations)
                        add("wechat_api_mock_history", "pass", "local",
                            "API模拟journal与server身份及所需操作、素材和草稿历史可只读核对；不是微信上线证明。")
                        add("wechat_api_pending_recovery", "warning" if pending else "pass", "local",
                            f"API模拟journal中需恢复或核对的操作：{pending}；doctor不会执行对账或写入。")
                    except (sqlite3.Error, WorkflowError, ValueError, TypeError, KeyError, AttributeError, OSError):
                        add("wechat_api_mock_history", "blocked", "local",
                            "API模拟journal/server缺失、绑定不符、含待checkpoint的WAL，或操作/回执历史无法核对。",
                            "保留journal、server和主状态的整体备份；恢复并核对原历史，不能建空库后重传。")
                else:
                    add("wechat_api_mock_history", "pass", "local",
                        "尚无API模拟上传历史；doctor不创建journal或server。")
            elif binding_ok and operations:
                remote = path.with_name(path.name + ".mock.sqlite3")
                legacy = path.parent / "wechat-mock.sqlite3"
                bound = db.execute("SELECT value FROM wc_meta WHERE key='mock_remote'").fetchone()
                bound_ok = bool(bound and bound[0] == remote.name)
                try:
                    reject_symlink_path(remote)
                    history_ok = not ((legacy.exists() or legacy.is_symlink()) and not bound_ok)
                    with _read_database(remote, {"mock_operations", "mock_media", "mock_drafts"}):
                        pass
                except (sqlite3.Error, WorkflowError, OSError):
                    history_ok = False
                add("mock_remote_history", "pass" if history_ok else "blocked", "local",
                    "已有上传操作必须保留对应的独立模拟回执库及历史绑定。",
                    "历史回执丢失或旧共享库未核对时停止；不能创建空库后假定上传不存在。")
        except (sqlite3.Error, WorkflowError):
            add("state_schema", "blocked", "local", "现有状态库不可用、属于其他模块或版本不受支持。",
                "保留原库和备份；使用正确版本或新的公众号状态路径，不能清库重试未知上传。")
        finally:
            if db is not None:
                db.close()
    elif location_ok:
        add("state_schema", "pass", "local", "尚无状态库；后续本地操作才会创建独立状态。")

    source_enabled = bool(cfg["source_allowed_domains"] and cfg["source_network_enabled"])
    add("source_access", "pass" if source_enabled else "warning", "local",
        "公开来源配置开关和域名白名单已设置；每次仍需显式网络声明和来源范围校验。" if source_enabled else
        "公开来源网络开关关闭或白名单为空；继续使用离线响应，不自动读取网络。")
    add("public_source_transport", "pass", "local",
        "已实现DNS固定公网IP与TLS验证的公共HTTPS读取层；构造不联网，成功读取仍未核实。")
    add("source_freshness", "warning", "local", "每篇资料时效与授权在成稿、批准和上传前单独核查。")
    add("offline_wechat_recovery", "pass", "local",
        "已有接口journal只读诊断、更新重试基线与目标未决保护；只核对本地历史，不证明远端状态或允许重传。")
    add("live_wechat_adapter", "blocked", "wechat-draft", "统一适配器已实现默认关闭的HTTPS连接层；CLI仍只允许模拟，真实账号未接入验收。",
        "先确认账号能力、现行官方契约和授权，再连接安全凭据及经审核稿件的真实受控流程。")
    add("wechat_api_contract", "unknown", "wechat-draft", "API路径、字段、素材限制和令牌约定尚未对照可访问的现行微信官方文档验证。",
        "接入前逐项核实当前官方接口契约及账号实际权限，模拟成功不构成验证。")
    add("account_permissions", "unknown", "wechat-draft", "未读取公众号后台，主体、认证及实际接口权限未确认。",
        "由持有人确认素材、草稿和分析权限；不能仅按个人/企业类型推断。")
    add("credential_management", "blocked", "wechat-draft", "已实现内存令牌缓存、过期刷新、并发保护与失败冷却；实际安全凭据渠道、共享刷新和出口白名单尚未确认。",
        "凭据仅显式安全注入，默认不读；确认保管、共享使用与撤销方式，勿把密钥放进聊天或仓库。")
    add("real_reconciliation", "blocked", "wechat-draft", "已实现回执ID优先查询、无ID候选人工确认及持久尝试/查询上限；真实平台行为尚未验证。",
        "受控实号验证一致性、字段、分页与回读；唯一新候选也不能自动认领，结果不明不重传。")
    add("wechat_media_and_layout", "blocked", "wechat-draft", "本地data图片及模拟素材地址（含API模拟的HTTP形状地址）未经过真实微信上传。",
        "确认接口限制及授权、替换官方素材地址并验证草稿与手机客户端。")
    add("editorial_platform_policy", "unknown", "wechat-draft", "AI 标识、原创声明适用条件及审核责任人未完成账号侧确认。",
        "按接入时实际平台要求确认；维持人工审核，不自动冒用原创。")
    add("automatic_composition", "blocked", "automated", "已实现通用模型请求及受控HTTPS传输层，但业务管线仅接纳模拟响应，真实价格预留与账单结算尚未启用。",
        "按集中清单确认来源外发、供应商、角色模型及完整费项；补齐真实费用与恢复闭环后再放行。")
    add("source_runtime_policy", "unknown", "automated", "来源范围、访问条款、速率和持续采集授权尚未确认；没有生产轮询与每站点持久速率控制。",
        "逐来源确认权限和频率要求；需要额外控制时先实现并测试，不能以单次读取替代持续授权。")
    add("scheduled_worker", "blocked", "automated", "定时运行按要求关闭，且没有生产 worker/调度部署。",
        "仅在完整流程验收并获授权后配置独立任务、日志、备份与告警。")
    add("live_analytics", "unknown", "automated", "指标目前仅支持人工导入，没有真实账号数据链路。",
        "确认可用字段、文章身份、统计口径、时间窗口和可验证归因。")

    scopes = {"local"}
    if target in ("wechat-draft", "automated"):
        scopes.add("wechat-draft")
    if target == "automated":
        scopes.add("automated")
    blockers = [c["code"] for c in checks if c["scope"] in scopes
                and c["status"] in ("blocked", "unknown")]
    local_ready = not any(c["scope"] == "local" and c["status"] == "blocked" for c in checks)
    return {"checked_at": now_iso(), "target": target, "ready": not blockers,
            "local_ready": local_ready, "wechat_draft_ready": False, "automation_ready": False,
            "public_publish_and_mass_send": "not_implemented_not_in_scope",
            "blockers": blockers, "checks": checks, "inspection_only": True,
            "network_calls": 0, "credentials_read": False, "state_mutations": 0}
