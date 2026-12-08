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
  keep_if_strong INTEGER DEFAULT 0, trail_pct REAL DEFAULT 3,
  created TEXT, last_run TEXT, next_run TEXT, last_review TEXT, last_wa TEXT);
CREATE TABLE IF NOT EXISTS holdings(
  profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, shares INTEGER NOT NULL, cost_p INTEGER NOT NULL,
  manual_lock INTEGER DEFAULT 0, opened TEXT, fee_p INTEGER, stop_p INTEGER, target_p INTEGER, stop_hit INTEGER DEFAULT 0, target_hit INTEGER DEFAULT 0,
  horizon TEXT, trail_pct REAL, peak_p INTEGER, archetype TEXT DEFAULT '', regime TEXT DEFAULT '', be_locked INTEGER DEFAULT 0,
  PRIMARY KEY(profile_id, symbol));
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id INTEGER NOT NULL, epoch INTEGER NOT NULL,
  ts TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, shares INTEGER NOT NULL,
  price_p INTEGER NOT NULL, fee_p INTEGER NOT NULL, source TEXT NOT NULL, reason TEXT,
  realized_p INTEGER DEFAULT 0, charges_json TEXT, buy_fee_p INTEGER, buy_fee_est INTEGER DEFAULT 0,
  archetype TEXT DEFAULT '', regime TEXT DEFAULT '', hold_days INTEGER DEFAULT 0, entry_ts TEXT DEFAULT '',
  horizon TEXT DEFAULT '', exit_kind TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS watchlist(profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, PRIMARY KEY(profile_id, symbol));
CREATE TABLE IF NOT EXISTS cooldowns(profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, until TEXT NOT NULL, PRIMARY KEY(profile_id, symbol));
CREATE TABLE IF NOT EXISTS signals(
  symbol TEXT NOT NULL, source TEXT NOT NULL, ts TEXT NOT NULL, verdict TEXT,
  rsi REAL, macd REAL, ma_buy INTEGER, ma_sell INTEGER, ind_buy INTEGER, ind_sell INTEGER,
  reliable INTEGER DEFAULT 1, PRIMARY KEY(symbol, source));
CREATE TABLE IF NOT EXISTS nccpl_var(
  date TEXT NOT NULL, symbol TEXT NOT NULL, var_value REAL, haircut REAL, avg26 REAL, acc_qty REAL, half_hour REAL, free_float REAL,
  PRIMARY KEY(date, symbol));
CREATE TABLE IF NOT EXISTS nccpl_flows(
  date TEXT NOT NULL, kind TEXT NOT NULL, client TEXT NOT NULL, sec_code TEXT NOT NULL DEFAULT '', sector TEXT DEFAULT '', market TEXT NOT NULL DEFAULT '',
  buy_vol REAL, buy_val REAL, sell_vol REAL, sell_val REAL, net_vol REAL, net_val REAL, usd REAL, date_guess INTEGER DEFAULT 0,
  client_group TEXT DEFAULT '', implied_buy_px REAL, implied_sell_px REAL,
  PRIMARY KEY(date, kind, client, sec_code, market));
CREATE TABLE IF NOT EXISTS nccpl_settle(
  date TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT DEFAULT '', trade_vol REAL, trade_val REAL, uin_vol REAL, uin_val REAL, pct_vol REAL, pct_val REAL,
  PRIMARY KEY(date, symbol));
CREATE TABLE IF NOT EXISTS nccpl_mfs(
  date TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT DEFAULT '', open_vol REAL, open_val REAL, release_vol REAL, release_val REAL, takeup_vol REAL, takeup_val REAL,
  markup REAL, net_vol REAL, net_val REAL, net_pct REAL, free_float REAL, pct_financed REAL,
  PRIMARY KEY(date, symbol));
CREATE TABLE IF NOT EXISTS symbol_map(
  symbol TEXT PRIMARY KEY, slug TEXT NOT NULL, verified INTEGER DEFAULT 0, manual INTEGER DEFAULT 0, updated TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, profile_id INTEGER, kind TEXT, message TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_trades_p ON trades(profile_id, epoch, ts);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, profile_id INTEGER, epoch INTEGER DEFAULT 0, kind TEXT, symbol TEXT, trade_id INTEGER,
  description TEXT, amount_p INTEGER, balance_p INTEGER);
CREATE INDEX IF NOT EXISTS ix_ledger_p ON ledger(profile_id, id);
CREATE TABLE IF NOT EXISTS api_tokens(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, token_hash TEXT UNIQUE, prefix TEXT, created TEXT, last_used TEXT, revoked INTEGER DEFAULT 0,
  scope TEXT DEFAULT 'read');
CREATE TABLE IF NOT EXISTS push_devices(
  id INTEGER PRIMARY KEY AUTOINCREMENT, token_id INTEGER, fcm_token TEXT UNIQUE NOT NULL, profiles TEXT, platform TEXT DEFAULT 'android', name TEXT DEFAULT '',
  created TEXT, last_seen TEXT, last_ok TEXT, last_error TEXT, fails INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS price_orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id INTEGER NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, shares INTEGER NOT NULL,
  price_p INTEGER NOT NULL, direction TEXT NOT NULL, price_at_create_p INTEGER, status TEXT NOT NULL DEFAULT 'pending',
  created TEXT, expires TEXT, note TEXT, trade_id INTEGER, filled_at TEXT, source TEXT, reason TEXT, client_id TEXT, epoch INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS ix_po_p ON price_orders(profile_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_po_client ON price_orders(profile_id, client_id) WHERE client_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS price_alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, token_id INTEGER, client_id TEXT, profile_id INTEGER DEFAULT 0, symbol TEXT NOT NULL, kind TEXT NOT NULL,
  target_p INTEGER, pct REAL, ref_p INTEGER, repeat INTEGER DEFAULT 0, armed INTEGER DEFAULT 1, status TEXT NOT NULL DEFAULT 'active',
  note TEXT, created TEXT, fires INTEGER DEFAULT 0, last_fired TEXT, last_price_p INTEGER);
CREATE INDEX IF NOT EXISTS ix_pa_status ON price_alerts(status, symbol);
CREATE UNIQUE INDEX IF NOT EXISTS ux_pa_client ON price_alerts(token_id, client_id) WHERE client_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS mobile_devices(
  mobile_id TEXT PRIMARY KEY, token_id INTEGER UNIQUE, created TEXT, last_upload TEXT);
CREATE TABLE IF NOT EXISTS mobile_files(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mobile_id TEXT NOT NULL, name TEXT NOT NULL, original TEXT, size INTEGER, mime TEXT, sha256 TEXT, note TEXT,
  uploaded TEXT, deleted INTEGER DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS ux_mf_name ON mobile_files(mobile_id, name);
CREATE INDEX IF NOT EXISTS ix_mf_hash ON mobile_files(mobile_id, sha256);
CREATE TABLE IF NOT EXISTS api_orders(
  token_id INTEGER NOT NULL, client_id TEXT NOT NULL, profile_id INTEGER, payload TEXT, response TEXT, ts TEXT, PRIMARY KEY(token_id, client_id));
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
        if "detail" not in [r[1] for r in c.execute("PRAGMA table_info(events)").fetchall()]:
            c.execute("ALTER TABLE events ADD COLUMN detail TEXT")      # upgrade from the first version
        have = [r[1] for r in c.execute("PRAGMA table_info(profiles)").fetchall()]
        if "keep_if_strong" not in have:
            c.execute("ALTER TABLE profiles ADD COLUMN keep_if_strong INTEGER DEFAULT 0")     # upgrade: hold at max profit while STRONG BUY
        if "trail_pct" not in have:
            c.execute("ALTER TABLE profiles ADD COLUMN trail_pct REAL DEFAULT 3")
        if "fee_p" not in [r[1] for r in c.execute("PRAGMA table_info(holdings)").fetchall()]:
            c.execute("ALTER TABLE holdings ADD COLUMN fee_p INTEGER")                          # upgrade: charges inside the cost (NULL = unknown, estimated)
        have_h = [r[1] for r in c.execute("PRAGMA table_info(holdings)").fetchall()]
        for col, ddl in (("stop_p", "INTEGER"), ("target_p", "INTEGER"), ("stop_hit", "INTEGER DEFAULT 0"), ("target_hit", "INTEGER DEFAULT 0"),
                         ("horizon", "TEXT"), ("trail_pct", "REAL"), ("peak_p", "INTEGER"),
                         ("archetype", "TEXT DEFAULT ''"), ("regime", "TEXT DEFAULT ''"), ("be_locked", "INTEGER DEFAULT 0")):
            if col not in have_h:
                c.execute(f"ALTER TABLE holdings ADD COLUMN {col} {ddl}")                       # upgrade: the stop-loss and target saved with a position
        have_t = [r[1] for r in c.execute("PRAGMA table_info(trades)").fetchall()]
        if "charges_json" not in have_t:
            c.execute("ALTER TABLE trades ADD COLUMN charges_json TEXT")                        # upgrade: itemised charges per trade
        if "buy_fee_est" not in have_t:
            c.execute("ALTER TABLE trades ADD COLUMN buy_fee_est INTEGER DEFAULT 0")              # upgrade: 1 when the buy charges were estimated, not recorded
        if "buy_fee_p" not in have_t:
            c.execute("ALTER TABLE trades ADD COLUMN buy_fee_p INTEGER")                        # upgrade: buy-side charges inside the cost of the shares sold
        for col, ddl in (("archetype", "TEXT DEFAULT ''"), ("regime", "TEXT DEFAULT ''"), ("hold_days", "INTEGER DEFAULT 0"),
                         ("entry_ts", "TEXT DEFAULT ''"), ("horizon", "TEXT DEFAULT ''"), ("exit_kind", "TEXT DEFAULT ''")):
            if col not in have_t:
                c.execute(f"ALTER TABLE trades ADD COLUMN {col} {ddl}")
        if "scope" not in [r[1] for r in c.execute("PRAGMA table_info(api_tokens)").fetchall()]:
            c.execute("ALTER TABLE api_tokens ADD COLUMN scope TEXT DEFAULT 'read'")          # upgrade: existing tokens stay view-only
        have_nf = [r[1] for r in c.execute("PRAGMA table_info(nccpl_flows)").fetchall()]
        for col, ddl in (("client_group", "TEXT DEFAULT ''"), ("implied_buy_px", "REAL"), ("implied_sell_px", "REAL")):
            if col not in have_nf:
                c.execute(f"ALTER TABLE nccpl_flows ADD COLUMN {col} {ddl}")
        c.execute("CREATE INDEX IF NOT EXISTS ix_nccpl_flows_dm ON nccpl_flows(date, market, kind)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_events_p ON events(profile_id, ts)")
        from . import ledger
        ledger.backfill(c)                                              # first start after upgrading: rebuild from trade history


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


def log_event(profile_id, kind, message, detail=None):
    """Timeline entry. profile_id 0 = system-wide. kind: user | autopilot | scan | alert | whatsapp | system | profile.
    detail: optional dict (children lines, trade ids...) shown as a tree on the Timeline tab."""
    from .util import iso
    with tx() as c:
        cur = c.execute("INSERT INTO events(ts,profile_id,kind,message,detail) VALUES(?,?,?,?,?)",
                        (iso(), profile_id, kind, message[:2000], json.dumps(detail) if detail else None))
        return cur.lastrowid
