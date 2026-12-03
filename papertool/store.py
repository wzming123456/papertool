import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Conflict(Exception):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, encrypted_totp TEXT NOT NULL,
    last_totp_step INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE IF NOT EXISTS account_snapshot (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, reason TEXT NOT NULL, equity TEXT, cash TEXT,
    buying_power TEXT, position_value TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS snapshot_time ON account_snapshot(at);
CREATE TABLE IF NOT EXISTS order_audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    symbol TEXT, side TEXT, qty TEXT, limit_price TEXT, submitted INTEGER NOT NULL,
    result TEXT NOT NULL, order_id TEXT, client_order_id TEXT, http_status INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS watchlist (symbol TEXT PRIMARY KEY, added_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS previews (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
    expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS order_reservations (
    symbol TEXT PRIMARY KEY, client_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS strategy_signals (
    id TEXT PRIMARY KEY, at TEXT NOT NULL, rule TEXT NOT NULL, symbol TEXT NOT NULL,
    side TEXT NOT NULL, proposal TEXT NOT NULL, reason TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', reviewed_at TEXT, reviewed_by TEXT
);
"""


class Store:
    def __init__(self, path: Path, symbols=()):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            if db.execute("INSERT OR IGNORE INTO app_meta VALUES ('watchlist_initialized', '1')").rowcount:
                db.executemany("INSERT INTO watchlist VALUES (?, ?)", [(s, utc_now()) for s in symbols])

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def metadata(self, key, default):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO app_meta VALUES (?, ?)", (key, default))
            return db.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()[0]

    def set_metadata(self, key, value):
        with self.connect() as db:
            db.execute("INSERT INTO app_meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, value))

    def add_user(self, name, password, totp):
        try:
            with self.connect() as db:
                db.execute("INSERT INTO users (username,password_hash,encrypted_totp) VALUES (?,?,?)",
                           (name, password, totp))
        except sqlite3.IntegrityError:
            raise Conflict("用户名已经存在。") from None

    def user(self, name):
        with self.connect() as db:
            return db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()

    def consume_totp(self, name, step):
        with self.connect() as db:
            return bool(db.execute("UPDATE users SET last_totp_step=? WHERE username=? AND last_totp_step<?",
                                   (step, name, step)).rowcount)

    def save_snapshot(self, reason, data=None, error=None):
        data = data or {}
        at = utc_now()
        with self.connect() as db:
            db.execute("INSERT INTO account_snapshot (at,reason,equity,cash,buying_power,position_value,error) "
                       "VALUES (?,?,?,?,?,?,?)", (at, reason, data.get("equity"), data.get("cash"),
                                                  data.get("buying_power"), data.get("position_value"), error))
        return at

    def last_snapshot(self):
        with self.connect() as db:
            row = db.execute("SELECT at, error FROM account_snapshot ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def history(self, after=None, until=None):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM account_snapshot WHERE at>=? AND at<? ORDER BY at DESC,id DESC LIMIT 2000",
                              (after or "", until or "9999")).fetchall()
        return [dict(row) for row in reversed(rows)]

    def log(self, actor, action, result, *, order=None, submitted=False, order_id=None,
            client_id=None, status=None, error=None):
        order = order or {}
        with self.connect() as db:
            db.execute("INSERT INTO order_audit (at,actor,action,symbol,side,qty,limit_price,submitted,result,"
                       "order_id,client_order_id,http_status,error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (utc_now(), actor, action, order.get("symbol"), order.get("side"), order.get("qty"),
                        order.get("limit_price"), int(submitted), result, order_id, client_id, status, error))

    def audit(self, limit=100, before=None):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM order_audit WHERE id<? ORDER BY id DESC LIMIT ?",
                              (before if before is not None else 2**63-1, limit)).fetchall()
        return [dict(row) for row in rows]

    def watchlist(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM watchlist ORDER BY added_at,symbol")]

    def add_symbol(self, symbol):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO watchlist VALUES (?,?)", (symbol, utc_now()))

    def remove_symbol(self, symbol):
        with self.connect() as db:
            db.execute("DELETE FROM watchlist WHERE symbol=?", (symbol,))

    def preview(self, actor, action, payload, ttl=120):
        preview_id = uuid4().hex
        now = time.time()
        with self.connect() as db:
            db.execute("DELETE FROM previews WHERE expires<?", (now - 86400,))
            db.execute("INSERT INTO previews (id,actor,action,payload,expires) VALUES (?,?,?,?,?)",
                       (preview_id, actor, action, json.dumps(payload), now + ttl))
        return preview_id

    def consume_preview(self, preview_id, actor, action, order_id=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM previews WHERE id=? AND actor=? AND action=?",
                             (preview_id, actor, action)).fetchone()
            if not row or row["used"] or row["expires"] <= time.time():
                raise Conflict("预览不存在、已过期或已使用，请重新预览。")
            data = json.loads(row["payload"])
            if order_id is not None and data.get("id") != order_id:
                raise Conflict("撤单预览与当前订单不匹配。")
            db.execute("UPDATE previews SET used=1 WHERE id=?", (preview_id,))
        return data

    def reservation(self, symbol):
        with self.connect() as db:
            row = db.execute("SELECT client_id FROM order_reservations WHERE symbol=?", (symbol,)).fetchone()
        return row[0] if row else None

    def reserve(self, symbol, client_id):
        with self.connect() as db:
            if not db.execute("INSERT OR IGNORE INTO order_reservations VALUES (?,?)", (symbol, client_id)).rowcount:
                raise Conflict("该标的有一笔正在提交、待确认或未完成的订单。")

    def release(self, symbol, client_id):
        with self.connect() as db:
            db.execute("DELETE FROM order_reservations WHERE symbol=? AND client_id=?", (symbol, client_id))

    def signal(self, signal_id, rule, symbol, side, proposal, reason):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO strategy_signals (id,at,rule,symbol,side,proposal,reason) "
                       "VALUES (?,?,?,?,?,?,?)", (signal_id, utc_now(), rule, symbol, side, proposal, reason))

    def signals(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM strategy_signals ORDER BY at DESC LIMIT 100")]

    def review_signal(self, signal_id, actor, decision):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM strategy_signals WHERE id=? AND state='pending'", (signal_id,)).fetchone()
            if not row:
                raise Conflict("策略信号不存在或已经处理。")
            at = utc_now()
            db.execute("UPDATE strategy_signals SET state=?,reviewed_at=?,reviewed_by=? WHERE id=?",
                       (decision, at, actor, signal_id))
            db.execute("INSERT INTO order_audit (at,actor,action,symbol,side,submitted,result) VALUES (?,?,?,?,?,0,?)",
                       (at, actor, "strategy_review", row["symbol"], row["side"], decision))
        return {**dict(row), "state": decision, "reviewed_at": at, "reviewed_by": actor}
