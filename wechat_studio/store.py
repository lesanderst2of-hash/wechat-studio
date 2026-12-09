"""Independent SQLite queue, reservations and receipts. Never opens an X database."""

import json
import os
import sqlite3
from contextlib import contextmanager

from .safety import WorkflowError, canonical, now_iso, reject_symlink_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS wc_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wc_candidates(
 id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, day TEXT NOT NULL,
 category TEXT NOT NULL, state TEXT NOT NULL, article TEXT NOT NULL,
 review TEXT, approval TEXT, preview TEXT, receipt TEXT, reason TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wc_topics(
 id TEXT PRIMARY KEY, category TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wc_costs(
 id INTEGER PRIMARY KEY, article_id TEXT NOT NULL, day TEXT NOT NULL,
 stage TEXT NOT NULL, attempt INTEGER NOT NULL, reserved_micros INTEGER NOT NULL,
 state TEXT NOT NULL, actual_micros INTEGER, simulation INTEGER NOT NULL,
 created_at TEXT NOT NULL, UNIQUE(article_id,stage,attempt));
CREATE TABLE IF NOT EXISTS wc_operations(
 id TEXT PRIMARY KEY, article_id TEXT NOT NULL, kind TEXT NOT NULL,
 payload_hash TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 receipt TEXT, updated_at TEXT NOT NULL, expected_payload TEXT);
CREATE TABLE IF NOT EXISTS wc_feedback(
 id TEXT PRIMARY KEY, article_id TEXT, payload TEXT NOT NULL, observed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wc_generation_jobs(
 id TEXT PRIMARY KEY, topic_id TEXT UNIQUE NOT NULL, input_hash TEXT NOT NULL,
 day TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL,
 article TEXT, writer_receipt TEXT, independent_review TEXT, reason TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS wc_candidates_day ON wc_candidates(day);
CREATE INDEX IF NOT EXISTS wc_jobs_day ON wc_generation_jobs(day);
CREATE INDEX IF NOT EXISTS wc_jobs_input ON wc_generation_jobs(input_hash);
CREATE INDEX IF NOT EXISTS wc_costs_article ON wc_costs(article_id, stage);
CREATE INDEX IF NOT EXISTS wc_costs_day ON wc_costs(day);
CREATE INDEX IF NOT EXISTS wc_operations_article ON wc_operations(article_id);
CREATE INDEX IF NOT EXISTS wc_feedback_article ON wc_feedback(article_id);
CREATE TABLE IF NOT EXISTS wc_topic_uses(
 url TEXT PRIMARY KEY, title TEXT NOT NULL, day TEXT NOT NULL,
 article_id TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wc_article_files(
 path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, media_id TEXT,
 state TEXT NOT NULL, detail TEXT, updated_at TEXT NOT NULL);
"""


class Store:
    def __init__(self, path):
        self.path = reject_symlink_path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(not n.startswith(("wc_", "sqlite_", "mock_")) for n in names):
                raise WorkflowError("foreign_database_refused")
            # Refusing a future schema must be read-only, including file permissions.
            if "wc_meta" in names:
                existing = db.execute("SELECT value FROM wc_meta WHERE key='schema'").fetchone()
                if existing and existing[0] != "1":
                    raise WorkflowError("unknown_schema")
            os.chmod(self.path, 0o600)
            db.execute("PRAGMA busy_timeout=10000")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA +
                             "\nINSERT OR IGNORE INTO wc_meta VALUES('schema','1');\nCOMMIT;")
            # Additive, nullable snapshot: old operations keep their raw-only proof.
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(wc_operations)")}
            if "expected_payload" not in columns:
                db.execute("ALTER TABLE wc_operations ADD COLUMN expected_payload TEXT")
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            db.close()
            raise
        self.db = db

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, article_id):
        r = self.db.execute("SELECT * FROM wc_candidates WHERE id=?", (article_id,)).fetchone()
        if r is None:
            raise WorkflowError("candidate_not_found")
        return self.decode(r)

    @staticmethod
    def decode(row):
        r = dict(row)
        for key in ("article", "review", "approval", "preview", "receipt"):
            if r.get(key) is not None:
                r[key] = json.loads(r[key])
        return r

    def all(self):
        return [self.decode(r) for r in self.db.execute(
            "SELECT * FROM wc_candidates ORDER BY created_at,id")]

    def create(self, article, fp, day, limit):
        with self.transaction() as db:
            old = db.execute("SELECT * FROM wc_candidates WHERE id=? OR fingerprint=?",
                             (article["id"], fp)).fetchone()
            if old:
                if old["id"] == article["id"] and old["fingerprint"] != fp:
                    raise WorkflowError("candidate_id_conflict")
                return self.decode(old), False
            count = self.daily_slots(db, day)
            own_job = db.execute("SELECT 1 FROM wc_generation_jobs WHERE id=? AND day=?",
                                 (article["id"], day)).fetchone()
            if limit == 0 or count >= limit and not own_job:
                raise WorkflowError("daily_candidate_limit")
            at = now_iso()
            db.execute("INSERT INTO wc_candidates(id,fingerprint,day,category,state,article,"
                       "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                       (article["id"], fp, day, article["category"], "candidate", canonical(article),
                        at, at))
        return self.get(article["id"]), True

    @staticmethod
    def daily_slots(db, day):
        return db.execute("SELECT count(*) FROM (SELECT id FROM wc_candidates WHERE day=? "
                          "UNION SELECT id FROM wc_generation_jobs WHERE day=?)",
                          (day, day)).fetchone()[0]

    @staticmethod
    def decode_generation(row):
        value = dict(row)
        for key in ("payload", "article", "writer_receipt", "independent_review"):
            if value.get(key) is not None:
                value[key] = json.loads(value[key])
        return value

    def generation(self, aid):
        row = self.db.execute("SELECT * FROM wc_generation_jobs WHERE id=?", (aid,)).fetchone()
        if row is None:
            raise WorkflowError("generation_not_found")
        return self.decode_generation(row)

    def start_generation(self, aid, topic_id, input_hash, day, payload, limit):
        with self.transaction() as db:
            old = db.execute("SELECT * FROM wc_generation_jobs WHERE id=? OR topic_id=?",
                             (aid, topic_id)).fetchone()
            if old is not None:
                if old["input_hash"] != input_hash:
                    raise WorkflowError("generation_input_conflict")
                return self.decode_generation(old), False
            # Task identifiers do not make an unchanged brief a new writing job.
            old = db.execute("SELECT * FROM wc_generation_jobs WHERE input_hash=? "
                             "ORDER BY created_at,id LIMIT 1", (input_hash,)).fetchone()
            if old is not None:
                return self.decode_generation(old), False
            if db.execute("SELECT 1 FROM wc_candidates WHERE id=?", (aid,)).fetchone():
                raise WorkflowError("candidate_id_conflict")
            if self.daily_slots(db, day) >= limit:
                raise WorkflowError("daily_candidate_limit")
            at = now_iso()
            db.execute("INSERT INTO wc_generation_jobs(id,topic_id,input_hash,day,state,payload,"
                       "created_at,updated_at) VALUES(?,?,?,?,'pending',?,?,?)",
                       (aid, topic_id, input_hash, day, canonical(payload), at, at))
        return self.generation(aid), True

    def change_generation(self, aid, state, **fields):
        if set(fields) - {"article", "writer_receipt", "independent_review", "reason"}:
            raise WorkflowError("invalid_generation_update")
        updates, values = ["state=?", "updated_at=?"], [state, now_iso()]
        for key, value in fields.items():
            updates.append(key + "=?")
            values.append(value if key == "reason" or value is None else canonical(value))
        values.append(aid)
        with self.transaction() as db:
            if db.execute("UPDATE wc_generation_jobs SET " + ",".join(updates) + " WHERE id=?",
                          values).rowcount != 1:
                raise WorkflowError("generation_not_found")
        return self.generation(aid)

    def change(self, article_id, state, *, expected=None, **fields):
        if set(fields) - {"review", "approval", "preview", "receipt", "reason"}:
            raise WorkflowError("invalid_state_update")
        args = [state, now_iso()]
        updates = ["state=?", "updated_at=?"]
        for k, v in fields.items():
            updates.append(k + "=?")
            args.append(canonical(v) if k != "reason" and v is not None else v)
        args.append(article_id)
        where = "id=?"
        if expected is not None:
            where += " AND state=?"
            args.append(expected)
        with self.transaction() as db:
            if db.execute("UPDATE wc_candidates SET " + ",".join(updates) + " WHERE " + where,
                          args).rowcount != 1:
                raise WorkflowError("state_conflict")
        return self.get(article_id)

    def reserve(self, article_id, day, stage, amount, cfg, *, simulation=True):
        from .safety import money

        amount = money(amount)
        with self.transaction() as db:
            attempt = db.execute("SELECT count(*) FROM wc_costs WHERE article_id=? AND stage=?",
                                 (article_id, stage)).fetchone()[0] + 1
            if attempt > cfg["budget"]["max_attempts"]:
                raise WorkflowError("retry_limit")
            spent = "CASE WHEN simulation=1 OR state!='complete' THEN reserved_micros ELSE actual_micros END"
            article_total = db.execute("SELECT coalesce(sum(" + spent + "),0) FROM wc_costs "
                                       "WHERE article_id=?", (article_id,)).fetchone()[0]
            daily_total = db.execute("SELECT coalesce(sum(" + spent + "),0) FROM wc_costs "
                                     "WHERE day=?", (day,)).fetchone()[0]
            if article_total + amount > money(cfg["budget"]["per_article_usd"]):
                raise WorkflowError("article_budget_exhausted")
            if daily_total + amount > money(cfg["budget"]["daily_usd"]):
                raise WorkflowError("daily_budget_exhausted")
            cur = db.execute("INSERT INTO wc_costs(article_id,day,stage,attempt,reserved_micros,"
                             "state,simulation,created_at) VALUES(?,?,?,?,?,'reserved',?,?)",
                             (article_id, day, stage, attempt, amount,
                              1 if simulation else 0, now_iso()))
            return cur.lastrowid

    def settle_mock(self, reservation):
        self.db.execute("UPDATE wc_costs SET state='complete',actual_micros=0 WHERE id=? "
                        "AND state='reserved' AND simulation=1", (reservation,))

    def settle_real(self, reservation, actual_usd):
        """Settle a real reservation from a provider-reported actual cost.

        An unknown actual (None) is never settled: mock rows complete at a
        synthetic zero, but a real call whose bill is not yet known must stay
        outstanding so it is never conflated with a free simulation.
        """
        from .safety import money

        if actual_usd is None:
            raise WorkflowError("actual_cost_unknown")
        actual = money(actual_usd)
        with self.transaction() as db:
            row = db.execute("SELECT simulation,state FROM wc_costs WHERE id=?",
                             (reservation,)).fetchone()
            if row is None or row["simulation"] != 0 or row["state"] != "reserved":
                raise WorkflowError("cost_settlement_not_allowed")
            db.execute("UPDATE wc_costs SET state='complete',actual_micros=? WHERE id=?",
                       (actual, reservation))

    def mark_cost_unknown(self, reservation):
        """Record that a real call happened but its cost is not yet known.

        The row leaves 'reserved' without an actual: it keeps blocking the
        budget at its full reserved cap (the spent CASE in reserve() counts
        every non-complete row at reserved) until settle/billing catches up.
        """
        with self.transaction() as db:
            row = db.execute("SELECT simulation,state FROM wc_costs WHERE id=?",
                             (reservation,)).fetchone()
            if row is None or row["simulation"] != 0 or row["state"] != "reserved":
                raise WorkflowError("cost_settlement_not_allowed")
            db.execute("UPDATE wc_costs SET state='unknown' WHERE id=?", (reservation,))

    def topic_used(self, url):
        row = self.db.execute(
            "SELECT url, title, day, article_id, created_at FROM wc_topic_uses WHERE url=?",
            (url,)).fetchone()
        return dict(row) if row is not None else None

    def record_topic_use(self, url, title, day, article_id):
        if not isinstance(url, str) or not url or not isinstance(article_id, str):
            raise WorkflowError("invalid_topic_use")
        with self.transaction() as db:
            existing = db.execute("SELECT article_id FROM wc_topic_uses WHERE url=?",
                                  (url,)).fetchone()
            if existing is not None:
                if existing[0] != article_id:
                    raise WorkflowError("topic_already_used")
                return
            db.execute("INSERT INTO wc_topic_uses(url,title,day,article_id,created_at) "
                       "VALUES(?,?,?,?,?)",
                       (url, str(title)[:200], day, article_id, now_iso()))

    def costs(self):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM wc_costs ORDER BY id")]
        real = [r for r in rows if not r["simulation"]]
        settled = sum(r["actual_micros"] or 0 for r in real if r["state"] == "complete")
        return {"simulation": not real,
                "actual_paid_usd": settled / 1e6,
                "simulated_reserved_usd": sum(r["reserved_micros"] for r in rows
                                              if r["simulation"]) / 1e6,
                "real": {"settled_usd": settled / 1e6,
                         "outstanding_reserved_usd": sum(
                             r["reserved_micros"] for r in real
                             if r["state"] in ("reserved", "unknown")) / 1e6,
                         "unknown_count": sum(1 for r in real if r["state"] == "unknown")},
                "calls": rows}
