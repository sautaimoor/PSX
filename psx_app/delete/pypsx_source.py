"""pyPSX as an extra, hand-run data source for stock prices and history (https://pypsx.com, docs at https://docs.pypsx.com).

It never runs by itself: you press a button (or run `python psx_cli.py pypsx ...`) and it updates the stored data.

  test      checks that the key works (one small request)
  prices    one request for every stock's latest quote; updates price, change, volume and today's bar of the stocks we know
  history   daily bars for the stocks you hold (or the ones you name); adds only the days newer than what is stored

Credentials: a key ID (PK_... for the free paper key, AK_... for a live key) and its secret, created at markets.pypsx.com under
Settings. They are kept in the local database and are never sent anywhere except to pyPSX, never shown again and never logged.
Paper keys go to https://paper-api.pypsx.com and live keys to https://api.pypsx.com; the host cannot be changed, so the secret can
only be sent to those two addresses.
"""
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from . import config, db, xmlstore
from .util import iso, now_pkt, safe_symbol, to_p

log = logging.getLogger("psx")

HOSTS = {"PK": "https://paper-api.pypsx.com", "AK": "https://api.pypsx.com"}
KEY_ID_RE = re.compile(r"(PK|AK)_[A-Za-z0-9_\-]{8,64}")
MAX_HISTORY_SYMBOLS = 100
DEFAULT_HISTORY_DAYS = 250
TIMEOUT = 25
MAX_WAIT = 60                                  # longest we wait when pyPSX says "retry after"
_state = {"running": False, "action": None, "done": 0, "total": 0, "message": ""}
_lock = threading.Lock()


class PyPSXError(Exception):
    pass


# ---------------- credentials ----------------
def set_credentials(key_id, secret):
    """Save the key. Empty key ID and secret removes it."""
    key_id, secret = str(key_id or "").strip(), str(secret or "").strip()
    if not key_id and not secret:
        db.set_kv("pypsx_cred", None)
        return status()
    if not KEY_ID_RE.fullmatch(key_id):
        raise ValueError("The key ID should start with PK_ (free paper key) or AK_ (live key) followed by letters and digits")
    if not 8 <= len(secret) <= 200 or re.search(r"\s", secret):
        raise ValueError("The secret looks wrong. Paste the secret exactly as shown when the key was created (no spaces)")
    db.set_kv("pypsx_cred", {"key_id": key_id, "secret": secret})
    return status()


def _cred():
    c = db.get_kv("pypsx_cred", None)
    if not c or not c.get("key_id") or not c.get("secret"):
        raise PyPSXError("No pyPSX key saved yet. Create one at markets.pypsx.com (Settings), then save the key ID and secret here")
    return c


def host_for(key_id):
    return HOSTS[key_id[:2]]


def status():
    c = db.get_kv("pypsx_cred", None) or {}
    kid = c.get("key_id") or ""
    with _lock:
        st = dict(_state)
    return {"configured": bool(kid and c.get("secret")), "key_id": kid, "mode": ("live" if kid.startswith("AK") else "paper") if kid else None,
            "host": host_for(kid) if kid else None, "last": db.get_kv("pypsx_last", None), "running": st["running"], "progress": st}


# ---------------- requests ----------------
def _get(path, params=None):
    """One authenticated GET. Waits and retries on 429/503 as pyPSX asks. Returns the decoded JSON."""
    import requests
    if config.demo_mode():
        raise PyPSXError("Demo mode is on, so there is no network. pyPSX only works in normal mode")
    c = _cred()
    url = host_for(c["key_id"]) + path
    headers = {"PYPSX-API-KEY-ID": c["key_id"], "PYPSX-API-SECRET-KEY": c["secret"], "Accept": "application/json"}
    last = ""
    for attempt in range(4):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
        except requests.RequestException as e:
            last = "network problem: " + type(e).__name__
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code == 200:
            try:
                return r.json()
            except ValueError:
                raise PyPSXError("pyPSX answered with something that is not JSON")
        detail = ""
        try:
            detail = str((r.json() or {}).get("detail") or "")[:200]
        except Exception:
            pass
        if r.status_code in (429, 503):
            try:
                wait = float(r.headers.get("Retry-After") or 5)
            except ValueError:
                wait = 5
            last = f"pyPSX is busy (HTTP {r.status_code})"
            if attempt < 3:
                time.sleep(min(max(wait, 1), MAX_WAIT))
                continue
            raise PyPSXError(last + ". Wait a minute and try again")
        if r.status_code in (401, 403):
            raise PyPSXError("pyPSX refused the key (HTTP %d). Check the key ID and secret, and that the key is for market data. %s" % (r.status_code, detail))
        if r.status_code == 404:
            raise PyPSXError("pyPSX has no data for that request (HTTP 404). " + detail)
        if r.status_code == 410:
            raise PyPSXError("pyPSX retired this route (HTTP 410). " + detail)
        raise PyPSXError("pyPSX error HTTP %d. %s" % (r.status_code, detail))
    raise PyPSXError(last or "pyPSX could not be reached")


# ---------------- parsing ----------------
def _num(v):
    try:
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def parse_quotes(payload):
    """Quotes from a /market/prices (or snapshot) answer, whatever shape it takes: a list, a dict of symbols, or an envelope.
    Returns [{symbol, price, change_pct, volume, high, low, ldcp, ts}] and skips entries without a usable price."""
    items = payload
    if isinstance(items, dict):
        for k in ("symbols", "data", "quotes", "prices"):
            if k in items:
                items = items[k]
                break
        else:
            items = [items] if "symbol" in items else []
    if isinstance(items, dict):                                   # {"OGDC": {...}, ...}
        items = [dict(v, symbol=v.get("symbol") or k) for k, v in items.items() if isinstance(v, dict)]
    out = []
    for q in items if isinstance(items, list) else []:
        if not isinstance(q, dict):
            continue
        try:
            sym = safe_symbol(q.get("symbol"))
        except ValueError:
            continue
        price = _num(q.get("price") if q.get("price") is not None else q.get("current"))
        if not price or price <= 0:
            continue
        ts = _num(q.get("timestamp_ms"))
        out.append({"symbol": sym, "price": price, "change_pct": _num(q.get("change_pct")), "volume": _num(q.get("volume")),
                    "high": _num(q.get("high")), "low": _num(q.get("low")), "ldcp": _num(q.get("ldcp")), "ts_ms": ts})
    return out


def parse_bars(payload):
    """Daily bars from a /v1/historical answer: {"data": [...]} or a bare list. Returns [{d, c, v, o, h, l}] oldest first."""
    items = payload.get("data") if isinstance(payload, dict) else payload
    out = []
    for b in items if isinstance(items, list) else []:
        if not isinstance(b, dict):
            continue
        d = str(b.get("date") or b.get("d") or "")[:10]
        c = _num(b.get("close"))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) or not c or c <= 0:
            continue
        row = {"d": d, "c": c, "v": int(_num(b.get("volume")) or 0), "provisional": False}
        for src, dst in (("open", "o"), ("high", "h"), ("low", "l")):
            v = _num(b.get(src))
            if v and v > 0:
                row[dst] = v
        out.append(row)
    out.sort(key=lambda x: x["d"])
    return out


# ---------------- actions ----------------
def _record(action, ok, message, **details):
    rec = {"action": action, "ok": ok, "at": iso(), "message": message}
    rec.update(details)
    db.set_kv("pypsx_last", rec)
    return rec


def test():
    """One small request that proves the key works."""
    try:
        data = _get("/market/prices", {"symbols": "OGDC"})
    except PyPSXError as e:
        _record("test", False, str(e))
        raise
    q = parse_quotes(data)
    c = _cred()
    if q:
        msg = f"Connected ({'live' if c['key_id'].startswith('AK') else 'paper'} key). OGDC is PKR {q[0]['price']:,.2f}."
    else:
        msg = "Connected, and the key works. There is no live quote right now (the market may be closed)."
    _record("test", True, msg)
    return {"ok": True, "message": msg, "quotes": q[:1]}


def update_prices():
    """Latest quote for every stock in one request. Updates the stocks we already know; ignores the rest."""
    try:
        data = _get("/market/prices")
    except PyPSXError as e:
        _record("prices", False, str(e))
        raise
    quotes = parse_quotes(data)
    if not quotes:
        msg = "pyPSX returned no live quotes (the market may be closed). Nothing was changed."
        _record("prices", True, msg, updated=0, skipped=0)
        return {"ok": True, "updated": 0, "skipped": 0, "message": msg}
    from . import signals
    known = {r["symbol"] for r in db.rows("SELECT symbol FROM companies")}
    now_s, updated, skipped, newest = iso(), 0, 0, None
    with db.tx() as c:
        for q in quotes:
            if q["symbol"] not in known:
                skipped += 1
                continue
            qs = now_s
            if q["ts_ms"]:                                           # keep the quote's own time so an old quote still counts as old
                try:
                    qs = datetime.fromtimestamp(q["ts_ms"] / 1000.0, config.TZ).isoformat(timespec="seconds")
                except (OverflowError, OSError, ValueError):
                    qs = now_s
            q["qs"] = qs
            c.execute("UPDATE companies SET price_p=?, change_pct=COALESCE(?, change_pct), volume=COALESCE(?, volume), quote_updated=? WHERE symbol=?",
                      (to_p(q["price"]), q["change_pct"], int(q["volume"]) if q["volume"] else None, qs, q["symbol"]))
            updated += 1
            newest = max(newest or qs, qs)
    for q in quotes:
        if q["symbol"] in known:
            xmlstore.upsert_bar(q["symbol"], q["qs"][:10], q["price"], q["volume"], None, q["high"], q["low"])
            signals.compute_local(q["symbol"])
    db.set_kv("last_quotes_at", iso())
    msg = f"Updated {updated} stocks from pyPSX" + (f" ({skipped} unknown symbols ignored)" if skipped else "") + (f". Newest quote time: {newest[:16].replace('T', ' ')}" if newest else "")
    _record("prices", True, msg, updated=updated, skipped=skipped)
    db.log_event(0, "system", "pyPSX: " + msg)
    return {"ok": True, "updated": updated, "skipped": skipped, "message": msg}


def _history_one(symbol, days):
    """Add the days newer than what is stored. Returns how many bars were added."""
    bars, meta = xmlstore.load_history(symbol)
    final = [b for b in bars if not b["provisional"]]
    last = max((b["d"] for b in final), default=None)
    today = now_pkt().date()
    if last:
        start = (max(today - timedelta(days=days), _d(last) + timedelta(days=1))).isoformat()
    else:
        start = (today - timedelta(days=days)).isoformat()
    if start > today.isoformat():
        return 0
    params = {"start": start, "end": today.isoformat(), "limit": 10000, "adjust_splits": "false" if last else "true"}
    new, cursor = [], None
    for _ in range(10):
        p = dict(params, **({"cursor": cursor} if cursor else {}))
        data = _get("/v1/historical/" + safe_symbol(symbol), p)
        new += parse_bars(data)
        cursor = data.get("next_cursor") if isinstance(data, dict) else None
        if not cursor:
            break
    new = [b for b in new if not last or b["d"] > last]
    if not new:
        return 0
    have = {b["d"] for b in new}
    merged = [b for b in bars if not (b["provisional"] and b["d"] in have)] + new
    xmlstore.save_history(symbol, merged, meta.get("source") or "pypsx")
    return len(new)


def _d(s):
    from datetime import date
    return date.fromisoformat(s)


def held_symbols():
    return [r["symbol"] for r in db.rows("SELECT DISTINCT symbol FROM holdings ORDER BY symbol")]


def update_history(symbols=None, days=DEFAULT_HISTORY_DAYS, progress=None):
    """Daily bars for the given stocks, or for every stock you hold. Runs one stock at a time."""
    syms = []
    for s in (symbols or held_symbols()):
        s = safe_symbol(s)
        if s not in syms:
            syms.append(s)
    if not syms:
        raise PyPSXError("No stocks to update. You hold none, so name the symbols you want, for example OGDC, HBL")
    if len(syms) > MAX_HISTORY_SYMBOLS:
        raise PyPSXError(f"At most {MAX_HISTORY_SYMBOLS} stocks at a time")
    days = max(5, min(int(days or DEFAULT_HISTORY_DAYS), 3000))
    added, failed = {}, {}
    from . import signals
    for i, s in enumerate(syms):
        if progress:
            progress(i, len(syms), s)
        try:
            n = _history_one(s, days)
            added[s] = n
            if n:
                signals.compute_local(s)
        except PyPSXError as e:
            failed[s] = str(e)[:160]
            if "refused the key" in str(e) or "No pyPSX key" in str(e):
                break                                              # no point trying the rest
        except Exception as e:                                     # a bad answer for one stock must not stop the others
            log.exception("pypsx history %s", s)
            failed[s] = "unexpected error: " + type(e).__name__
    total = sum(added.values())
    msg = f"History: {total} new daily bars for {len(added)} stocks" + (f"; {len(failed)} failed" if failed else "")
    _record("history", not failed, msg, added=added, failed=failed)
    if total:
        db.log_event(0, "system", "pyPSX: " + msg)
    return {"ok": not failed, "added": added, "failed": failed, "message": msg}


def start_history(symbols=None, days=DEFAULT_HISTORY_DAYS):
    """Run update_history in a background thread so the page does not wait. Poll status()."""
    _cred()                                                       # fail now, not in the thread, when there is no key
    if symbols:
        symbols = [safe_symbol(x) for x in symbols]
    with _lock:
        if _state["running"]:
            raise PyPSXError("An update is already running")
        _state.update(running=True, action="history", done=0, total=0, message="Starting...")

    def progress(i, n, s):
        with _lock:
            _state.update(done=i, total=n, message=f"Reading {s} ({i + 1} of {n})")

    def work():
        try:
            update_history(symbols, days, progress)
        except Exception as e:
            _record("history", False, str(e))
        finally:
            with _lock:
                _state.update(running=False, message="")
    threading.Thread(target=work, daemon=True, name="pypsx-history").start()
    return {"started": True}
