"""Day range and 52-week range for a stock, and a guide that turns them into sensible max-profit / max-loss settings.

Source order: PSX company page (dps.psx.com.pk) -> Investing.com overview page (only if mapped and not rate-limited)
-> our own stored closing prices (52-week only). The page is read by its labels ("Day Range", "52-Week Range"), so a
change to the page's layout does not break it.
"""
import re
from datetime import timedelta
from bs4 import BeautifulSoup
from . import db, config, urls, psx_source, investing, xmlstore, trading, market
from .util import iso, now_pkt, parse_iso, safe_symbol

_NUM = r"(\d[\d,]*(?:\.\d+)?)"
_SEP = r"\s*(?:-|–|—|to)\s*"
DAY_RE = re.compile(r"day['’]?s?\s*range[^\d]{0,12}" + _NUM + _SEP + _NUM, re.I)
WEEK_RE = re.compile(r"52[\s-]*(?:week|wk)s?\s*range[^\d]{0,12}" + _NUM + _SEP + _NUM, re.I)
CACHE_OPEN_MIN, CACHE_CLOSED_MIN = 20, 6 * 60


def _f(x):
    return float(x.replace(",", ""))


def _pair(rx, text):
    for m in rx.finditer(text):
        lo, hi = _f(m.group(1)), _f(m.group(2))
        if 0 < lo <= hi:
            return {"low": lo, "high": hi}
    return None


def parse_ranges(html):
    """{'day': {low,high}|None, 'week52': {low,high}|None} from a PSX or Investing.com stock page."""
    text = BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)
    return {"day": _pair(DAY_RE, text), "week52": _pair(WEEK_RE, text)}


def _from_history(symbol):
    bars, _ = xmlstore.load_history(symbol)
    closes = [b["c"] for b in bars[-252:]]
    if len(closes) < 20:
        return None
    return {"low": min(closes), "high": max(closes)}


def _fetch(symbol):
    if config.demo_mode():
        w = _from_history(symbol)
        row = db.row("SELECT price_p FROM companies WHERE symbol=?", (symbol,))
        px = (row["price_p"] / 100.0) if row and row["price_p"] else None
        day = {"low": round(px * 0.985, 2), "high": round(px * 1.012, 2)} if px else None
        return {"day": day, "week52": w, "source": "demo data"}
    errs = []
    try:
        r = parse_ranges(psx_source._get(urls.build("psx_company", symbol=safe_symbol(symbol))))
        if r["day"] or r["week52"]:
            return {**r, "source": "PSX company page"}
        errs.append("PSX page had no range")
    except Exception as e:
        errs.append(f"PSX: {e}")
    m = db.row("SELECT slug FROM symbol_map WHERE symbol=?", (symbol,))
    if m and not investing.is_blocked():
        try:
            r = parse_ranges(investing.http_get(urls.build("inv_page", slug=m["slug"])))
            if r["day"] or r["week52"]:
                return {**r, "source": "Investing.com"}
        except Exception as e:
            errs.append(f"Investing.com: {e}")
    w = _from_history(symbol)
    if w:
        return {"day": None, "week52": w, "source": "our stored closing prices", "note": "; ".join(errs)}
    return {"day": None, "week52": None, "source": None, "note": "; ".join(errs)}


def get_ranges(symbol, force=False):
    symbol = safe_symbol(symbol)
    key = "ranges:" + symbol
    c = db.get_kv(key)
    if c and not force:
        ttl = CACHE_OPEN_MIN if market.is_open() else CACHE_CLOSED_MIN
        if now_pkt() - parse_iso(c["ts"]) < timedelta(minutes=ttl):
            return c
    r = _fetch(symbol)
    r["ts"] = iso()
    if r.get("day") or r.get("week52") or not c:
        db.set_kv(key, r)
        return r
    return c                                                         # keep the last good copy when a refresh fails


def _round(x, n=2):
    return None if x is None else round(x, n)


def guide(pid, symbol, force=False, max_profit=None, max_loss=None):
    """Ranges plus what the profile's current limits mean in rupees, with suggested limits."""
    symbol = safe_symbol(symbol)
    p = trading.get_profile(pid)
    comp = db.row("SELECT price_p, volatility, name FROM companies WHERE symbol=?", (symbol,))
    price = comp["price_p"] / 100.0 if comp and comp["price_p"] else None
    hold = db.row("SELECT shares, cost_p FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol))
    cost = hold["cost_p"] / hold["shares"] / 100.0 if hold else None
    ref = cost or price
    r = get_ranges(symbol, force)
    day, wk = r.get("day"), r.get("week52")
    mp = float(max_profit) if max_profit not in (None, "") else p["max_profit_pct"]      # the form's unsaved values, if given
    ml = float(max_loss) if max_loss not in (None, "") else p["max_loss_pct"]
    if not 0 < mp <= 1000 or not 0 < ml < 100:
        raise trading.OrderError("Max profit must be above 0 and max loss between 0 and 100")
    out = {"symbol": symbol, "name": comp["name"] if comp else "", "price": price, "avg_cost": _round(cost), "reference": _round(ref),
           "reference_is": "your average cost" if cost else "the current price", "day": day, "week52": wk,
           "source": r.get("source"), "asof": r.get("ts"), "note": r.get("note"),
           "max_profit_pct": mp, "max_loss_pct": ml, "daily_move_pct": _round(comp["volatility"]) if comp and comp["volatility"] else None,
           "target_price": _round(ref * (1 + mp / 100.0)) if ref else None, "stop_price": _round(ref * (1 - ml / 100.0)) if ref else None,
           "hints": [], "suggest": None}
    if not ref:
        out["hints"].append("No price for this stock yet, so limits cannot be translated into rupees.")
        return out
    h = out["hints"]
    if day and price:
        out["day_swing_pct"] = _round((day["high"] / day["low"] - 1) * 100)
    if wk and price:
        span = wk["high"] - wk["low"]
        out["position_52w_pct"] = _round((price - wk["low"]) / span * 100, 1) if span > 0 else None
        up = (wk["high"] / ref - 1) * 100
        down = (1 - wk["low"] / ref) * 100
        out["to_52w_high_pct"], out["to_52w_low_pct"] = _round(up, 1), _round(down, 1)
        if out["target_price"] > wk["high"]:
            h.append(f"Your max profit {mp:g}% means PKR {out['target_price']:,.2f}, which is above the 52-week high "
                     f"(PKR {wk['high']:,.2f}). The stock has not traded that high in a year, so it may never trigger.")
        else:
            h.append(f"Your max profit {mp:g}% means PKR {out['target_price']:,.2f}, inside the 52-week range "
                     f"(high PKR {wk['high']:,.2f}).")
        if out["stop_price"] < wk["low"]:
            h.append(f"Your max loss {ml:g}% means PKR {out['stop_price']:,.2f}, below the 52-week low "
                     f"(PKR {wk['low']:,.2f}). It would only trigger if the stock falls to a new yearly low.")
        else:
            h.append(f"Your max loss {ml:g}% means PKR {out['stop_price']:,.2f}, above the 52-week low (PKR {wk['low']:,.2f}).")
        if out["position_52w_pct"] is not None and out["position_52w_pct"] >= 90:
            h.append("The price is near its 52-week high, so there is little room above it for a profit target.")
        elif out["position_52w_pct"] is not None and out["position_52w_pct"] <= 10:
            h.append("The price is near its 52-week low. A stop just below it can trigger on a small further fall.")
        sp = round(up, 1) if up >= 2 else 10.0
        sl = round(down, 1) if down >= 2 else None
        out["suggest"] = {"max_profit_pct": max(1.0, min(sp, 100.0)),
                          "max_loss_pct": max(1.0, min(sl, 50.0)) if sl else None,
                          "why": "Profit target at the 52-week high, loss limit at the 52-week low, both measured from "
                                 + out["reference_is"] + ". These are reference points from past prices, not a forecast."}
    elif not wk:
        h.append("52-week range is not available right now, so no suggestion can be made.")
    dm = out["daily_move_pct"]
    if dm and ml < 2 * dm:
        h.append(f"This stock normally moves about {dm:.1f}% a day. A max loss of {ml:g}% is less than two days of normal "
                 f"movement, so everyday noise could trigger it.")
    return out
