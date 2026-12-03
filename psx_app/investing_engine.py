"""Hand-run controls for the Investing.com engine choice (built-in or Scrapling): status, a test request and a bulk update.

Nothing here runs by itself. The test and the update use the same throttled, block-aware download path as the rest of
the app, so a "blocked" answer pauses every Investing.com request for the usual time and the update stops at once.
"""
import logging
import re
import sys
import threading
from . import config, db, investing, investing_scrapling as sc, signals, urls
from .util import iso, safe_symbol

log = logging.getLogger("psx")
ENGINES = ("builtin", "scrapling")
MAX_SYMBOLS = 60
_state = {"running": False, "done": 0, "total": 0, "message": ""}
_lock = threading.Lock()


def _settings():
    return db.get_setting("investing_engine") or "builtin", db.get_setting("investing_engine_mode") or "http"


def set_engine(engine, mode):
    if engine not in ENGINES:
        raise ValueError("Engine must be builtin or scrapling")
    if mode not in sc.MODES:
        raise ValueError("Mode must be http or browser")
    if engine == "scrapling":
        ok, why = sc.available(mode)
        if not ok:
            raise ValueError(why)
    db.set_setting("investing_engine", engine)
    db.set_setting("investing_engine_mode", mode)
    db.log_event(0, "user", f"Investing.com engine set to {engine}" + (f" ({mode})" if engine == "scrapling" else ""))
    return status()


def status():
    engine, mode = _settings()
    ok_http, why_http = sc.available("http")
    ok_br, why_br = sc.available("browser")
    with _lock:
        st = dict(_state)
    return {"engine": engine, "mode": mode, "python": "%d.%d" % sys.version_info[:2], "scrapling_version": sc.version(),
            "scrapling_http": {"ok": ok_http, "reason": why_http}, "scrapling_browser": {"ok": ok_br, "reason": why_br},
            "blocked_until": iso(investing.blocked_until()) if investing.is_blocked() else None,
            "block_reason": db.get_kv("investing_block_reason", "") if investing.is_blocked() else "",
            "last": db.get_kv("investing_engine_last", None), "running": st["running"], "progress": st}


def _record(action, ok, message, **more):
    rec = {"action": action, "ok": ok, "at": iso(), "message": message}
    rec.update(more)
    db.set_kv("investing_engine_last", rec)
    return rec


def test(engine=None, mode=None):
    """Download and parse one sample technical page with the chosen engine (default: the saved one)."""
    saved_engine, saved_mode = _settings()
    engine, mode = engine or saved_engine, mode or saved_mode
    if engine not in ENGINES or mode not in sc.MODES:
        raise ValueError("Unknown engine or mode")
    if config.demo_mode():
        raise ValueError("Demo mode is on, so there is no network")
    slug = urls.BY_ID["inv_technical"]["sample"]["slug"]
    try:
        with investing.use_engine(engine, mode):
            p = investing.fetch_technical(slug)
    except investing.Blocked as e:
        _record("test", False, f"Investing.com said no: {e}", engine=engine)
        raise ValueError(f"Investing.com said no ({e}). Requests are paused; try again later")
    except (investing.FetchError, investing.ParseError) as e:
        _record("test", False, str(e)[:300], engine=engine)
        raise ValueError(str(e)[:300])
    msg = (f"Works with {engine}" + (f" ({mode})" if engine == "scrapling" else "") +
           f": {p.get('ticker') or slug}, daily verdict {p['verdict']}, RSI {p['rsi']}, MA {p['ma_buy']} buy / {p['ma_sell']} sell")
    _record("test", True, msg, engine=engine)
    return {"ok": True, "message": msg}


def default_symbols():
    rows = db.rows("SELECT symbol FROM holdings UNION SELECT symbol FROM watchlist ORDER BY symbol")
    return [r["symbol"] for r in rows]


def update(symbols=None, progress=None):
    """Fetch the Investing.com technical verdict for each stock (the engine saved in settings) and store it as the stock's signal."""
    syms = []
    for s in (symbols or default_symbols()):
        s = safe_symbol(s)
        if s not in syms:
            syms.append(s)
    if not syms:
        raise ValueError("No stocks to update. You hold and watch none, so type the symbols, for example OGDC, HBL")
    if len(syms) > MAX_SYMBOLS:
        raise ValueError(f"At most {MAX_SYMBOLS} stocks at a time (Investing.com is slow on purpose: 3 to 6 seconds a page)")
    done, failed, stopped = [], {}, None
    for i, s in enumerate(syms):
        if progress:
            progress(i, len(syms), s)
        try:
            signals.store_investing(s, investing.technical_for(s))
            done.append(s)
        except investing.Blocked as e:
            stopped = str(e)
            break
        except (investing.NoMapping, investing.ParseError, investing.FetchError) as e:
            failed[s] = str(e)[:160]
        except Exception as e:
            log.exception("investing engine %s", s)
            failed[s] = "unexpected error: " + type(e).__name__
    engine, mode = _settings()
    msg = f"Investing.com ({engine}): {len(done)} of {len(syms)} stocks updated"
    if failed:
        msg += f", {len(failed)} failed"
    if stopped:
        msg += f". Stopped early because Investing.com said no ({stopped}); requests are paused"
    _record("update", bool(done) and not failed and not stopped, msg, done=done, failed=failed, stopped=bool(stopped), engine=engine)
    if done:
        db.log_event(0, "system", msg)
    return {"ok": bool(done) and not failed and not stopped, "done": done, "failed": failed, "stopped": bool(stopped), "message": msg}


def start_update(symbols=None):
    """Run update() in a background thread so the page does not wait. Poll status()."""
    if config.demo_mode():
        raise ValueError("Demo mode is on, so there is no network")
    syms = [safe_symbol(x) for x in symbols] if symbols else None
    with _lock:
        if _state["running"]:
            raise ValueError("An update is already running")
        _state.update(running=True, done=0, total=0, message="Starting...")

    def progress(i, n, s):
        with _lock:
            _state.update(done=i, total=n, message=f"Reading {s} ({i + 1} of {n})")

    def work():
        try:
            update(syms, progress)
        except Exception as e:
            _record("update", False, str(e))
        finally:
            with _lock:
                _state.update(running=False, message="")
    threading.Thread(target=work, daemon=True, name="investing-engine").start()
    return {"started": True}
