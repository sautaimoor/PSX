"""SQLite access (WAL mode, short-lived connections, integer-paisa money)."""
import json
import sqlite3
from contextlib import contextmanager
from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS companies(
  symbol TEXT PRIMARY KEY, name TEXT, sector TEXT,
  in_kse100 INTEGER DEFAULT 0, in_kse30 INTEGER DEFAULT 0, in_kmi30 INTEGER DEFAULT 0,
  in_kmiall INTEGER DEFAULT 0, in_psxdiv20 INTEGER DEFAULT 0,
  price_p INTEGER, change_pct REAL, volume INTEGER,
  volatility REAL, tier TEXT, shariah TEXT, bars INTEGER DEFAULT 0,
  updated TEXT, quote_updated TEXT);
CREATE TABLE IF NOT EXISTS profiles(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,
  start_cash_p INTEGER NOT NULL, cash_p INTEGER NOT NULL, epoch INTEGER DEFAULT 1,
  shariah_only INTEGER DEFAULT 0, paused INTEGER DEFAULT 0,
  autopilot_on INTEGER DEFAULT 0, interval_min INTEGER DEFAULT 60,
  max_profit_pct REAL DEFAULT 20, max_loss_pct REAL DEFAULT 10, max_alloc_pct REAL DEFAULT 20,
  market_hours_only INTEGER DEFAULT 1, whatsapp_on INTEGER DEFAULT 0, manage_manual INTEGER DEFAULT 0,
  created TEXT, last_run TEXT, next_run TEXT, last_review TEXT, last_wa TEXT);
CREATE TABLE IF NOT EXISTS holdings(
  profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, shares INTEGER NOT NULL, cost_p INTEGER NOT NULL,
  manual_lock INTEGER DEFAULT 0, opened TEXT, PRIMARY KEY(profile_id, symbol));
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id INTEGER NOT NULL, epoch INTEGER NOT NULL,
  ts TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, shares INTEGER NOT NULL,
  price_p INTEGER NOT NULL, fee_p INTEGER NOT NULL, source TEXT NOT NULL, reason TEXT,
  realized_p INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS watchlist(profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, PRIMARY KEY(profile_id, symbol));
CREATE TABLE IF NOT EXISTS cooldowns(profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, until TEXT NOT NULL, PRIMARY KEY(profile_id, symbol));
CREATE TABLE IF NOT EXISTS signals(
  symbol TEXT NOT NULL, source TEXT NOT NULL, ts TEXT NOT NULL, verdict TEXT,
  rsi REAL, macd REAL, ma_buy INTEGER, ma_sell INTEGER, ind_buy INTEGER, ind_sell INTEGER,
  reliable INTEGER DEFAULT 1, PRIMARY KEY(symbol, source));
CREATE TABLE IF NOT EXISTS symbol_map(
  symbol TEXT PRIMARY KEY, slug TEXT NOT NULL, verified INTEGER DEFAULT 0, manual INTEGER DEFAULT 0, updated TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, profile_id INTEGER, kind TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS ix_trades_p ON trades(profile_id, epoch, ts);
"""


def connect():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def tx():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init():
    config.BASE.mkdir(parents=True, exist_ok=True)
    with tx() as c:
        c.executescript(SCHEMA)


def rows(sql, args=()):
    with tx() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def row(sql, args=()):
    r = rows(sql, args)
    return r[0] if r else None


def get_kv(key, default=None):
    r = row("SELECT value FROM kv WHERE key=?", (key,))
    if r is None:
        return default
    try:
        return json.loads(r["value"])
    except Exception:
        return default


def set_kv(key, value):
    with tx() as c:
        c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))


def get_setting(key):
    v = get_kv("setting:" + key, None)
    return config.DEFAULT_SETTINGS.get(key) if v is None else v


def all_settings():
    return {k: get_setting(k) for k in config.DEFAULT_SETTINGS}


def set_setting(key, value):
    if key not in config.DEFAULT_SETTINGS:
        raise KeyError(key)
    set_kv("setting:" + key, value)


def log_event(profile_id, kind, message):
    from .util import iso
    with tx() as c:
        c.execute("INSERT INTO events(ts,profile_id,kind,message) VALUES(?,?,?,?)",
                  (iso(), profile_id, kind, message[:2000]))
