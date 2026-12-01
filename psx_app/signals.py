"""Signal selection: Investing.com first (cached), PSX-computed fallback (clearly labelled)."""
import logging
from . import config, db, indicators as ind, investing, xmlstore
from .util import iso, age_minutes

log = logging.getLogger("psx.signals")
INVESTING_SOURCES = ("investing", "demo")   # sources allowed to trigger autopilot BUYS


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
    """Compute the indicator verdict from the XML price history (no network)."""
    bars, _ = xmlstore.load_history(symbol)
    sig = ind.compute_signal([b["c"] for b in bars])
    if config.demo_mode():
        sig["source"] = "demo"
    if persist:
        save_signal(symbol, sig)
    return sig


def best(symbol):
    """For display: freshest Investing.com verdict (<24h) else computed. Returns row dict or None."""
    for src in INVESTING_SOURCES:
        r = stored(symbol, src)
        if r and (age_minutes(r["ts"]) or 1e9) < 24 * 60:
            return r
    return stored(symbol, "computed") or stored(symbol, "demo")


def get_signal(symbol, allow_fetch=True, force=False):
    """Return a signal row (dict). Investing.com when possible, else computed fallback.

    Never raises for network/parse problems; the returned dict carries `note` explaining a fallback.
    """
    ttl = db.get_setting("signal_ttl_min")
    if config.demo_mode():
        sig = compute_local(symbol)
        return stored(symbol, "demo") or sig
    inv = stored(symbol, "investing")
    if inv and not force and (age_minutes(inv["ts"]) or 1e9) < ttl:
        return inv
    note, quiet = None, False
    if allow_fetch:
        try:
            p = investing.technical_for(symbol)
            sig = {"source": "investing", "verdict": p["verdict"], "rsi": p["rsi"], "macd": p["macd"],
                   "ma_buy": p["ma_buy"], "ma_sell": p["ma_sell"], "ind_buy": p["ind_buy"],
                   "ind_sell": p["ind_sell"], "reliable": 1}
            save_signal(symbol, sig)
            xmlstore.save_signal_snapshot(symbol, sig)
            return stored(symbol, "investing")
        except investing.Blocked as e:
            note = f"Investing.com blocked: {e}"
        except investing.NoMapping as e:
            note = f"Investing.com unavailable: {e}"
            quiet = getattr(e, "repeat", False)                                  # said once a day per stock, not on every scan
        except (investing.ParseError, investing.FetchError) as e:
            note = f"Investing.com unavailable: {e}"
        except Exception as e:  # never let one stock break a cycle
            note = f"Investing.com error: {e}"
        if not quiet:
            log.warning("%s: %s", symbol, note)
    comp = compute_local(symbol)
    row = stored(symbol, "computed") or comp
    row = dict(row)
    row["note"] = note or "Investing.com not fetched; using locally computed verdict"
    return row


def may_trigger_buy(sig):
    if not sig or sig.get("source") not in INVESTING_SOURCES or not sig.get("reliable", 1):
        return False
    age = age_minutes(sig.get("ts"))
    return age is not None and age <= db.get_setting("buy_signal_max_age_min")
