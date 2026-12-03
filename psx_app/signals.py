"""Signal selection: configurable between Auto (Investing.com if available, else PSX algorithm),
PSX Algorithm only, or strict Investing.com-only for buys.
"""
import logging
from . import config, db, indicators as ind, investing, xmlstore
from .util import iso, age_minutes

log = logging.getLogger("psx.signals")
INVESTING_SOURCES = ("investing", "demo")   # strict-mode sources allowed to trigger autopilot BUYS
VALID_MODES = ("auto", "psx", "investing")


def signal_source_mode():
    m = db.get_setting("signal_source") or "auto"
    return m if m in VALID_MODES else "auto"


def save_signal(symbol, sig):
    with db.tx() as c:
        c.execute(
            "INSERT INTO signals(symbol,source,ts,verdict,rsi,macd,ma_buy,ma_sell,ind_buy,ind_sell,reliable) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol,source) DO UPDATE SET ts=excluded.ts, "
            "verdict=excluded.verdict, rsi=excluded.rsi, macd=excluded.macd, ma_buy=excluded.ma_buy, "
            "ma_sell=excluded.ma_sell, ind_buy=excluded.ind_buy, ind_sell=excluded.ind_sell, reliable=excluded.reliable",
            (symbol, sig["source"], iso(), sig["verdict"], sig.get("rsi"), sig.get("macd"), sig.get("ma_buy", 0),
             sig.get("ma_sell", 0), sig.get("ind_buy", 0), sig.get("ind_sell", 0), int(sig.get("reliable", 1))))


def stored(symbol, source):
    return db.row("SELECT * FROM signals WHERE symbol=? AND source=?", (symbol, source))


def compute_local(symbol, persist=True):
    """Compute the full technical verdict from the stored OHLCV price history (no network)."""
    bars, _ = xmlstore.load_history(symbol)
    sig = ind.compute_signal(bars)
    if config.demo_mode():
        sig["source"] = "demo"
    if persist:
        save_signal(symbol, sig)
    return sig


def best(symbol):
    """For display: respects signal_source setting. Returns row dict or None."""
    mode = signal_source_mode()
    if mode != "psx":
        for src in INVESTING_SOURCES:
            r = stored(symbol, src)
            if r and (age_minutes(r["ts"]) or 1e9) < 24 * 60:
                return r
    return stored(symbol, "computed") or stored(symbol, "demo")


def store_investing(symbol, p):
    """Save a parsed Investing.com technical page as the stock's signal. Returns the stored row."""
    sig = {"source": "investing", "verdict": p["verdict"], "rsi": p["rsi"], "macd": p["macd"],
           "ma_buy": p["ma_buy"], "ma_sell": p["ma_sell"], "ind_buy": p["ind_buy"],
           "ind_sell": p["ind_sell"], "reliable": 1}
    save_signal(symbol, sig)
    xmlstore.save_signal_snapshot(symbol, sig)
    return stored(symbol, "investing")


def get_signal(symbol, allow_fetch=True, force=False):
    """Return a signal row (dict). Uses Investing.com when configured & available, else PSX local algorithm.

    Never raises for network/parse problems.
    """
    ttl = db.get_setting("signal_ttl_min")
    if config.demo_mode():
        sig = compute_local(symbol)
        return stored(symbol, "demo") or sig
    mode = signal_source_mode()
    show_warn = bool(db.get_setting("show_investing_warnings"))
    if mode == "psx":
        comp = compute_local(symbol)
        return dict(stored(symbol, "computed") or comp)
    inv = stored(symbol, "investing")
    if inv and not force and (age_minutes(inv["ts"]) or 1e9) < ttl:
        return inv
    note, quiet = None, False
    if allow_fetch and (mode == "investing" or not investing.is_blocked()):
        try:
            p = investing.technical_for(symbol)
            return store_investing(symbol, p)
        except investing.Blocked as e:
            note = f"Investing.com blocked: {e}"
            quiet = not show_warn
        except investing.NoMapping as e:
            note = f"Investing.com unavailable: {e}"
            quiet = getattr(e, "repeat", False) or not show_warn
        except (investing.ParseError, investing.FetchError) as e:
            note = f"Investing.com unavailable: {e}"
            quiet = not show_warn
        except Exception as e:  # never let one stock break a cycle
            note = f"Investing.com error: {e}"
            quiet = not show_warn
        if not quiet:
            log.warning("%s: %s", symbol, note)
    comp = compute_local(symbol)
    row = stored(symbol, "computed") or comp
    row = dict(row)
    if show_warn or mode == "investing":
        row["note"] = note or "Investing.com not fetched; using locally computed verdict"
    return row


def may_trigger_buy(sig):
    if not sig or not sig.get("reliable", 1):
        return False
    src = sig.get("source")
    mode = signal_source_mode()
    allowed = INVESTING_SOURCES if mode == "investing" else (*INVESTING_SOURCES, "computed")
    if src not in allowed:
        return False
    age = age_minutes(sig.get("ts"))
    return age is not None and age <= db.get_setting("buy_signal_max_age_min")
