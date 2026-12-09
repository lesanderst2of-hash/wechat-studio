"""Private SQLite state, authenticated encryption and durable request reservations.

Linux single-host storage only. Never delete/reset this store to recover a call.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat

from cryptography.fernet import Fernet
from .auth import AdminError


SCHEMA = '''
CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE attempts (
 id TEXT PRIMARY KEY, signature TEXT NOT NULL, created TEXT NOT NULL,
 day TEXT NOT NULL, count INTEGER NOT NULL, status TEXT NOT NULL, report TEXT);
CREATE INDEX attempt_day ON attempts(day);
'''


def private_dir(directory: Path):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('状态目录不存在或是符号链接，请先 init-state。')
    s = directory.stat()
    if s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) & 0o077:
        raise ValueError('状态目录必须属于服务用户且权限为 0700。')


def private_file(path: Path, *, create=False) -> int:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    s = os.fstat(fd)
    if (not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.geteuid()
            or stat.S_IMODE(s.st_mode) & 0o077):
        os.close(fd)
        raise ValueError('状态文件必须是服务用户独占的普通文件，权限 0600。')
    return fd


def initialize(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_dir(directory)
    paths = [directory / n for n in ('master.key', 'admin.sqlite3', 'operations.lock')]
    if any(p.exists() or p.is_symlink() for p in paths):
        raise ValueError('拒绝覆盖现有状态。请保留数据库和主密钥，不要通过重建清空调用记录。')
    key = Fernet.generate_key()
    for path in paths:
        fd = private_file(path, create=True)
        with os.fdopen(fd, 'wb') as f:
            if path.name == 'master.key':
                f.write(key)
            f.flush()
            os.fsync(f.fileno())
    with closing(sqlite3.connect(paths[1])) as db:
        db.executescript(SCHEMA)
        db.execute('INSERT INTO meta VALUES (?,?)', ('version', '1'))
        db.execute('INSERT INTO meta VALUES (?,?)',
                   ('key_check', Fernet(key).encrypt(b'studio-admin-v1').decode()))
        db.commit()


class Store:
    def __init__(self, directory: Path):
        private_dir(directory)
        self.directory = directory
        self.path = directory / 'admin.sqlite3'
        for name in ('master.key', 'admin.sqlite3', 'operations.lock'):
            fd = private_file(directory / name)
            os.close(fd)
        self.master = (directory / 'master.key').read_bytes()
        self.fernet = Fernet(self.master)
        with self.db() as db:
            version = db.execute("SELECT value FROM meta WHERE name='version'").fetchone()
            check = db.execute("SELECT value FROM meta WHERE name='key_check'").fetchone()
            if not version or version[0] != '1' or not check or self.fernet.decrypt(check[0]) != b'studio-admin-v1':
                raise ValueError('状态或主密钥不匹配，拒绝创建替代数据库。')

    @contextmanager
    def db(self):
        # mode=rw is essential: loss of a DB must not silently reset spending limits.
        connection = sqlite3.connect(self.path.resolve().as_uri() + '?mode=rw',
                                     uri=True, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        # WAL lets readers proceed alongside the single writer; busy_timeout
        # rides out brief lock contention instead of failing the request.
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('PRAGMA busy_timeout=5000')
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def exclusive(self):
        fd = private_file(self.directory / 'operations.lock')
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AdminError(409, '已有操作正在执行，请刷新状态，不要重复提交。') from None
            yield
        finally:
            os.close(fd)

    def bind(self, owner: str):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute("SELECT value FROM meta WHERE name='owner'").fetchone()
            if old and old[0] != owner:
                raise ValueError('状态库绑定的管理员或 Access 应用已改变，需先进行离线迁移。')
            db.execute('INSERT OR IGNORE INTO meta VALUES (?,?)', ('owner', owner))
            db.commit()

    def seal(self, obj):
        raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        if len(raw) > 2_000_000:
            raise ValueError('result size limit')
        return self.fernet.encrypt(raw).decode()

    def unseal(self, obj):
        return json.loads(self.fernet.decrypt(obj))

    def setting(self, name):
        with self.db() as db:
            row = db.execute('SELECT value FROM settings WHERE name=?', (name,)).fetchone()
            return self.unseal(row[0]) if row else None

    def save_setting(self, name, value):
        with self.exclusive(), self.db() as db:
            if value is None:
                db.execute('DELETE FROM settings WHERE name=?', (name,))
            else:
                db.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',
                           (name, self.seal(value)))

    def snapshot(self, limit):
        day = datetime.now(timezone.utc).date().isoformat()
        with self.db() as db:
            used = db.execute('SELECT COALESCE(SUM(count),0) FROM attempts WHERE day=?', (day,)).fetchone()[0]
            rows = db.execute('SELECT id,created,count,status FROM attempts ORDER BY created DESC LIMIT 50').fetchall()
            last = db.execute('SELECT report FROM attempts WHERE report IS NOT NULL ORDER BY created DESC LIMIT 1').fetchone()
            unresolved = db.execute("SELECT COUNT(*) FROM attempts WHERE status IN ('running','unknown')").fetchone()[0]
        return {'day': day, 'timezone': 'UTC', 'reserved': used, 'limit': limit,
                'remaining': max(0, limit-used), 'unresolved': unresolved,
                'history': [dict(r) for r in rows], 'last_report': self.unseal(last[0]) if last else None}

    def reserve(self, rid, signature, count, limit):
        now = datetime.now(timezone.utc)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM attempts WHERE id=?', (rid,)).fetchone()
            if old:
                if old['signature'] != signature:
                    raise AdminError(409, '请求编号与之前的参数不一致。')
                if old['status'] != 'complete':
                    raise AdminError(409, '旧请求结果未确认，不允许重放；请核对供应商账单。')
                return self.unseal(old['report'])
            if db.execute("SELECT 1 FROM attempts WHERE status IN ('running','unknown') LIMIT 1").fetchone():
                raise AdminError(409, '存在未决请求，请先核对账单并确认未决记录。')
            day = now.date().isoformat()
            used = db.execute('SELECT COALESCE(SUM(count),0) FROM attempts WHERE day=?', (day,)).fetchone()[0]
            if used + count > limit:
                raise AdminError(429, '今日 UTC 请求次数不足，本批未发出。')
            db.execute('INSERT INTO attempts VALUES (?,?,?,?,?,?,NULL)',
                       (rid, signature, now.isoformat(), day, count, 'running'))
            db.commit()  # Durable BEFORE any potentially billable provider request.
        return None

    def finish(self, rid, report, uncertain=False):
        with self.db() as db:
            db.execute('UPDATE attempts SET status=?,report=? WHERE id=? AND status=?',
                       ('unknown' if uncertain else 'complete', self.seal(report), rid, 'running'))

    def acknowledge(self, rid):
        # The OS lock prevents acknowledging a request that is still executing.
        with self.exclusive(), self.db() as db:
            updated = db.execute("UPDATE attempts SET status='acknowledged' WHERE id=? AND status IN ('running','unknown')", (rid,))
            if updated.rowcount != 1:
                raise AdminError(409, '没有可以确认的未决记录。')
        # No refund, no replay and no fabricated provider success.

    def report(self, rid):
        with self.db() as db:
            row = db.execute('SELECT report FROM attempts WHERE id=?', (rid,)).fetchone()
            if not row or not row[0]:
                raise AdminError(404, '该记录没有已保存的结果；不要重新发送原请求。')
            return self.unseal(row[0])
