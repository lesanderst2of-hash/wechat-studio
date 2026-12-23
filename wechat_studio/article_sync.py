"""Upload articles/ to the WeChat draft box and record successes.

The server only reads the repository checkout. After draft/add (or draft/update)
and a successful draft/get, the verified row is appended to uploaded-articles.json.
Nothing in this module deletes article files, commits, or pushes.
"""

import hashlib
import sqlite3
from pathlib import Path

from .adapter import AdapterError
from .article_files import (VIDEO_LIMIT, image_limit_problem,
                            limit_detail, parse_article, render_html, write_preview)
from .cover_art import render_title_cover
from .paths import data_root
from .safety import WorkflowError, atomic_json, load_json, now_iso, reject_symlink_path

_RECORD_KEYS = ("path", "content_hash", "title", "media_id", "uploaded_at", "verified")


def record_path_for(state, explicit=None):
    if explicit:
        return reject_symlink_path(explicit)
    root = data_root()
    if root is not None:
        return root / "uploaded-articles.json"
    state_path = Path(state)
    if state_path.parent.name == "state":
        return state_path.parent.parent / "uploaded-articles.json"
    return state_path.parent / "uploaded-articles.json"


def load_record(path):
    path = Path(path)
    if not path.exists():
        return {"version": 1, "articles": []}
    data = load_json(path)
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("articles"), list)):
        raise WorkflowError("uploaded_articles_record_invalid")
    for row in data["articles"]:
        if not isinstance(row, dict) or set(row) != set(_RECORD_KEYS) or row.get("verified") is not True:
            raise WorkflowError("uploaded_articles_record_invalid")
    return data


def save_record(path, data):
    atomic_json(path, {"version": 1, "articles": data["articles"]})


def list_record(path):
    if not Path(path).exists():
        return {"version": 1, "articles": []}
    return load_record(path)


def discover_articles(root):
    root = reject_symlink_path(root)
    if root.is_symlink() or not root.is_dir():
        raise WorkflowError("articles_dir_missing")
    found = []
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        if child.name.startswith(".") or child.name == "README.md":
            continue
        if child.is_symlink():
            continue
        if child.is_dir() and (child / "index.md").is_file():
            found.append(child)
    return found


def _lookup(store, key):
    row = store.db.execute("SELECT * FROM wc_article_files WHERE path=?", (key,)).fetchone()
    return dict(row) if row is not None else None


def _remember(store, key, content_hash, media_id, state, detail):
    with store.transaction() as db:
        db.execute(
            "INSERT INTO wc_article_files(path,content_hash,media_id,state,detail,updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
            "content_hash=excluded.content_hash, media_id=excluded.media_id, "
            "state=excluded.state, detail=excluded.detail, updated_at=excluded.updated_at",
            (key, content_hash, media_id, state, detail, now_iso()))


def _record_row(record, key):
    for row in record["articles"]:
        if row["path"] == key:
            return row
    return None


def _write_verified(record, path, row):
    kept = [item for item in record["articles"] if item["path"] != row["path"]]
    kept.append({key: row[key] for key in _RECORD_KEYS})
    kept.sort(key=lambda item: item["path"])
    record["articles"] = kept
    save_record(path, record)


def _op(key, role, digest):
    return role + "-" + hashlib.sha256(f"{key}|{role}|{digest}".encode()).hexdigest()[:40]


def _asset(path, author):
    data = path.read_bytes()
    return {
        "id": "cover",
        "role": "cover",
        "scope": "wechat",
        "license": "self_created",
        "license_basis": "article cover owned by the repository author",
        "owner": author,
        "path": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _draft_payload(article, html, thumb_media_id):
    return {
        "title": article["title"],
        "author": article["author"],
        "digest": article["digest"],
        "content": html,
        "content_source_url": "",
        "thumb_media_id": thumb_media_id,
        "show_cover_pic": 0,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }


def _upload_images(adapter, article):
    urls = {}
    for image in article["images"]:
        code = image_limit_problem(image["path"])
        if code:
            raise WorkflowError(code)
        data = image["path"].read_bytes()
        suffix = image["path"].suffix.lower()
        if suffix == ".png":
            filename, content_type = "image.png", "image/png"
        else:
            filename, content_type = "image.jpg", "image/jpeg"
        receipt = adapter.upload_body_image(
            data, filename, content_type,
            _op(article["path"], "inline", hashlib.sha256(data).hexdigest()))
        urls[image["ref"]] = receipt["url"]
    return urls


def _upload_cover(adapter, article, directory):
    if article["cover"] is not None:
        if article["cover"].suffix.lower() != ".png":
            raise WorkflowError("cover_png_required")
        if article["cover"].stat().st_size > 5_000_000:
            raise WorkflowError("cover_too_large")
        path = article["cover"]
        cleanup = None
    else:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (article["slug"] + "-cover.png")
        path.write_bytes(render_title_cover(article["title"]))
        cleanup = path
    try:
        receipt = adapter.upload_cover(
            _asset(path, article["author"]),
            _op(article["path"], "cover", hashlib.sha256(path.read_bytes()).hexdigest()))
        return receipt["media_id"]
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)


def _upload_videos(adapter, article):
    results = []
    for video in article["videos"]:
        item = {"path": video["ref"], "media_id": None, "error": None,
                "note": "草稿正文不能内嵌视频。上传成功时请在公众号编辑器手动插入 media_id。"}
        try:
            if video["path"].suffix.lower() != ".mp4":
                raise WorkflowError("unsupported_video")
            size = video["path"].stat().st_size
            if size > VIDEO_LIMIT:
                raise WorkflowError("video_exceeds_official_limit")
            data = video["path"].read_bytes()
            if b"ftyp" not in data[:64]:
                raise WorkflowError("unsupported_video")
            receipt = adapter.upload_video(
                data, article["title"], article["digest"][:120] or article["title"],
                _op(article["path"], "video", hashlib.sha256(data).hexdigest()))
            item["media_id"] = receipt["media_id"]
        except (AdapterError, WorkflowError, OSError) as ex:
            item["error"] = getattr(ex, "code", "video_upload_failed")
        results.append(item)
    return results


def _verified_draft(adapter, media_id, title):
    receipt = adapter.get_draft(media_id)
    payload = receipt.get("payload") if isinstance(receipt, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("media_id") != media_id
            or not isinstance(payload, dict) or payload.get("title") != title):
        raise WorkflowError("draft_verify_failed")
    return receipt


def _result(article, **extra):
    base = {"path": article["path"], "title": article["title"],
            "content_hash": article["content_hash"], "media_id": None,
            "verified": False, "videos": [], "preview": None, "error": None,
            "detail": None, "publications": 0, "mass_sends": 0}
    base.update(extra)
    return base


def sync_one(article, *, adapter, store, record, record_file, preview_dir, update=False,
             preview_only=False):
    urls_local = {}

    def local_url(ref):
        return urls_local.setdefault(ref, ref)

    notes = []
    for video in article["videos"]:
        notes.append(f"视频 {video['ref']} 不会写入正文，需在公众号编辑器手动插入。")
    try:
        preview = write_preview(article, Path(preview_dir), local_url, notes)
    except OSError:
        return _result(article, status="error", error="article_preview_unwritable",
                       message="本地预览无法写入，未上传，也未写入记录。")
    if preview_only:
        return _result(article, status="preview", preview=str(preview),
                       message="只生成了本地预览，没有上传。")
    try:
        row = _lookup(store, article["path"])
    except sqlite3.Error:
        return _result(article, status="error", error="article_state_unreadable",
                       preview=str(preview),
                       message="本地状态无法读取，未上传，也未写入记录。")
    recorded = _record_row(record, article["path"])
    verified = recorded is not None or (row is not None and row["state"] == "verified")
    previous_hash = (recorded or row or {}).get("content_hash")
    media_id = (recorded or {}).get("media_id") or (row or {}).get("media_id")
    if verified and previous_hash == article["content_hash"]:
        if recorded is None and row is not None and row["state"] == "verified" and media_id:
            _write_verified(record, record_file, {
                "path": article["path"], "content_hash": article["content_hash"],
                "title": article["title"], "media_id": media_id,
                "uploaded_at": row["updated_at"], "verified": True})
        return _result(article, status="skipped", reason="unchanged", media_id=media_id,
                       verified=True, preview=str(preview),
                       message="该路径已经上传并核对过，不重复上传。")
    if verified and previous_hash != article["content_hash"] and not update:
        # Keep the verified marker and the uploaded hash: overwriting either
        # would make a later run (e.g. with the record file missing) treat
        # this as a brand-new article and create a duplicate draft.
        _remember(store, article["path"], previous_hash, media_id,
                  "verified", "content_changed")
        return _result(article, status="skipped", reason="content_changed", media_id=media_id,
                       verified=True, preview=str(preview),
                       message="内容有变化，默认不重复上传，也未调用 draft_update。")
    try:
        for image in article["images"]:
            code = image_limit_problem(image["path"])
            if code:
                detail = limit_detail(image["path"], code)
                if verified:
                    _remember(store, article["path"], previous_hash, media_id, "verified", code)
                else:
                    _remember(store, article["path"], article["content_hash"], media_id, "error", code)
                return _result(article, status="error", error=code, detail=detail,
                               preview=str(preview), message=detail)
        if (row is not None and row["state"] == "unverified" and row["media_id"]
                and previous_hash == article["content_hash"] and not update):
            media_id = row["media_id"]
            _verified_draft(adapter, media_id, article["title"])
        else:
            urls = _upload_images(adapter, article)

            def remote_url(ref):
                if ref not in urls:
                    raise WorkflowError("article_image_missing")
                return urls[ref]

            html = render_html(article, remote_url)
            thumb = _upload_cover(adapter, article, Path(preview_dir))
            videos = _upload_videos(adapter, article)
            payload = _draft_payload(article, html, thumb)
            if update and verified and media_id and previous_hash != article["content_hash"]:
                adapter.update_draft(media_id, payload, _op(article["path"], "update", article["content_hash"]))
            else:
                created = adapter.create_draft(payload, _op(article["path"], "create", article["content_hash"]))
                media_id = created["media_id"]
            _verified_draft(adapter, media_id, article["title"])
            uploaded_at = now_iso()
            _remember(store, article["path"], article["content_hash"], media_id, "verified", "verified")
            _write_verified(record, record_file, {
                "path": article["path"], "content_hash": article["content_hash"],
                "title": article["title"], "media_id": media_id,
                "uploaded_at": uploaded_at, "verified": True})
            return _result(article, status="uploaded", media_id=media_id, verified=True,
                           videos=videos, preview=str(preview),
                           message="草稿已上传，draft/get 核对到该稿，已写入上传记录。文件仍留在仓库。")
        uploaded_at = now_iso()
        _remember(store, article["path"], article["content_hash"], media_id, "verified", "verified")
        _write_verified(record, record_file, {
            "path": article["path"], "content_hash": article["content_hash"],
            "title": article["title"], "media_id": media_id,
            "uploaded_at": uploaded_at, "verified": True})
        return _result(article, status="uploaded", media_id=media_id, verified=True,
                       preview=str(preview),
                       message="draft/get 核对到先前的草稿，已写入上传记录。没有新建草稿。")
    except (AdapterError, WorkflowError, OSError) as ex:
        code = getattr(ex, "code", "article_upload_failed")
        unverified = bool(media_id) and code in {"draft_verify_failed", "draft_not_found", "result_unknown"}
        if verified and not unverified:
            # A failed update attempt must not erase the verified draft link;
            # otherwise a later run without the record file would create a
            # duplicate draft instead of retrying the update.
            _remember(store, article["path"], previous_hash, media_id, "verified", code)
            return _result(article, status="error", error=code, media_id=media_id,
                           verified=True, preview=str(preview),
                           message="更新或核对失败，原已核对草稿的记录保留，仓库文件保留。")
        _remember(store, article["path"], article["content_hash"], media_id if unverified else None,
                  "unverified" if unverified else "error", code)
        return _result(article, status="error", error=code, media_id=media_id if unverified else None,
                       preview=str(preview), message="上传或核对失败，未写入 verified 记录，仓库文件保留。")


def sync_articles(articles_dir, *, store, adapter, record_file, preview_dir, update=False,
                  preview_only=False):
    record = load_record(record_file) if Path(record_file).exists() else {"version": 1, "articles": []}
    articles = []
    for folder in discover_articles(articles_dir):
        try:
            parsed = parse_article(folder)
        except WorkflowError as ex:
            articles.append({"path": folder.parent.name + "/" + folder.name, "status": "error",
                             "error": ex.code, "verified": False, "media_id": None,
                             "publications": 0, "mass_sends": 0,
                             "message": "文章无法解析，未上传，也未写入记录。"})
            continue
        try:
            articles.append(sync_one(parsed, adapter=adapter, store=store, record=record,
                                     record_file=record_file, preview_dir=preview_dir,
                                     update=update, preview_only=preview_only))
        except (WorkflowError, OSError, sqlite3.Error) as ex:
            articles.append({"path": parsed["path"], "status": "error",
                             "error": getattr(ex, "code", "article_sync_failed"),
                             "verified": False, "media_id": None,
                             "publications": 0, "mass_sends": 0,
                             "message": "该篇同步失败，未写入 verified 记录，批次继续。"})
    return {"publications": 0, "mass_sends": 0,
            "simulation": True if adapter is None else adapter.simulation,
            "record": str(Path(record_file)),
            "deleted": False, "pushed": False, "articles": articles}


def upload_article(folder, **kwargs):
    folder = reject_symlink_path(folder)
    if folder.is_file() and folder.name == "index.md":
        folder = folder.parent
    parsed = parse_article(folder)
    record_file = kwargs["record_file"]
    record = load_record(record_file) if Path(record_file).exists() else {"version": 1, "articles": []}
    item = sync_one(parsed, record=record, **{key: kwargs[key] for key in kwargs if key != "record_file"},
                    record_file=record_file)
    return {"publications": 0, "mass_sends": 0,
            "simulation": kwargs["adapter"].simulation if kwargs.get("adapter") is not None else True,
            "record": str(Path(record_file)), "deleted": False, "pushed": False,
            "articles": [item]}
