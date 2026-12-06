"""Horizon engine: gives every stock ONE primary holding horizon and the exit plan that goes with it.

  SHORT-TERM  (2-10 days, swing)      an RSI bounce, a MACD cross, or a 20-day-average breakout together with 1-5 days of institutional
                                      inflow into the stock's sector (NCCPL).   Target +6%, stop -2.5% (or 1.5 x the 20-day average range, kept between 2.5% and 4%).
  MEDIUM-TERM (2-8 weeks, positional) price above both its 50-day and 200-day averages and the sector's institutions have been buying
                                      for about 15 days (most days positive).   Target +15%, trailing stop 5% below the highest price since the buy.
  LONG-TERM   (3+ months, core)       a KSE-30 or PSX Dividend 20 member, or strong PSX fundamentals (P/E under 10 and a dividend yield of 5% or more),
                                      AND foreign corporates have been net buyers of the sector (15 days).   Target +25%, trailing stop 8%.

A stock can fit more than one; the primary horizon is the rarest one it fits (long, then medium, then short), and `also` lists the rest.
A stock that fits none gets the short-term plan flagged as a partial fit (`fit` = "partial"): the smallest target and the tightest stop.
Every figure is read from stored prices, NCCPL flow data and the PSX company page; none of it is a forecast and none of it is investment advice.
"""
import re
import time
from datetime import timedelta
from . import db, indicators as ind, nccpl, xmlstore
from .util import now_pkt, parse_iso, pkr

HORIZONS = {
    "short": {"label": "Short-Term", "span": "2-10 days (swing)", "target": 6.0, "stop": 2.5, "trail": None},
    "medium": {"label": "Medium-Term", "span": "2-8 weeks (positional)", "target": 15.0, "stop": 5.0, "trail": 5.0},
    "long": {"label": "Long-Term", "span": "3+ months (core)", "target": 25.0, "stop": 8.0, "trail": 8.0},
}
ORDER = ("long", "medium", "short")            # which fit becomes the primary one
SHORT_STOP_MIN, SHORT_STOP_MAX = 2.5, 4.0
MIN_FLOW_DAYS = 5                              # fewest saved NCCPL days that can say anything about a 15-day accumulation
SUSTAINED_SHARE = 0.6                          # share of the days that must be net buying for the accumulation to count as sustained
PE_LOW, YIELD_HIGH = 10.0, 5.0
NEAR_TARGET = 0.85                             # "near target": this share of the way from the entry to the target
CACHE_SECONDS = 300
_cache = {}


def clear_cache():
    _cache.clear()


def cfg_levels(horizon, cfg=None):
    """(target %, stop %, trailing %) for a horizon, with the profile's own numbers (keys hz_<horizon>_target / _stop / _trail) where set."""
    base = HORIZONS[horizon]
    cfg = cfg or {}

    def num(key, default):
        try:
            v = cfg.get(f"hz_{horizon}_{key}")
            return float(v) if v not in (None, "") and float(v) > 0 else default
        except (TypeError, ValueError):
            return default
    trail = num("trail", base["trail"]) if base["trail"] else None
    stop = trail if trail else num("stop", base["stop"])
    return num("target", base["target"]), stop, trail


# ---------------------------------------------------------------- NCCPL flows by day
def flows(days=15):
    """{sector code: {"dates": [...], "inst": [PKR per day], "foreign": [PKR per day]}} for the newest `days` saved trading days (regular market only;
    institutions = mutual funds + foreign corporates + banks/DFIs + insurance; the debt market and total rows are left out)."""
    hit = _cache.get(("flows", days))
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    dates = [r["d"] for r in db.rows("SELECT DISTINCT date d FROM nccpl_flows WHERE kind IN ('fipi_sector','lipi_sector') AND market='REG' ORDER BY date DESC LIMIT ?", (days,))]
    out = {"dates": sorted(dates), "sectors": {}}
    if dates:
        marks, cl = ",".join("?" * len(dates)), ",".join("?" * len(nccpl.INSTITUTIONS))
        rows = db.rows(f"SELECT date, sec_code, client, SUM(net_val) n FROM nccpl_flows WHERE kind IN ('fipi_sector','lipi_sector') AND market='REG' AND sec_code<>'' "
                       f"AND sec_code<>'S0036' AND date IN ({marks}) AND client IN ({cl}) GROUP BY date, sec_code, client", tuple(dates) + nccpl.INSTITUTIONS)
        idx = {d: i for i, d in enumerate(out["dates"])}
        for r in rows:
            sec = out["sectors"].setdefault(r["sec_code"], {"inst": [0.0] * len(dates), "foreign": [0.0] * len(dates)})
            v = float(r["n"] or 0)
            sec["inst"][idx[r["date"]]] += v
            if r["client"] == "FOREIGN CORPORATES":
                sec["foreign"][idx[r["date"]]] += v
    _cache[("flows", days)] = (time.time(), out)
    return out


def flow_view(raw_sector):
    """What the NCCPL data says about a stock's sector: short-term inflow (last 5 saved days), 15-day accumulation and foreign buying."""
    fl = flows(15)
    code, name = nccpl.sector_for(raw_sector)
    sec = fl["sectors"].get(code)
    out = {"sector": name, "code": code, "days": len(fl["dates"]), "known": bool(sec) and len(fl["dates"]) >= 1,
           "inflow_5d": None, "inst_15d": None, "positive_days": None, "sustained": None, "foreign_15d": None, "foreign_buying": None}
    if not sec:
        return out
    n = len(fl["dates"])
    out["inflow_5d"] = round(sum(sec["inst"][-5:]), 2)
    out["inst_15d"] = round(sum(sec["inst"]), 2)
    out["positive_days"] = sum(1 for v in sec["inst"] if v > 0)
    out["sustained"] = n >= MIN_FLOW_DAYS and out["inst_15d"] > 0 and out["positive_days"] >= SUSTAINED_SHARE * n
    out["foreign_15d"] = round(sum(sec["foreign"]), 2)
    out["foreign_buying"] = n >= MIN_FLOW_DAYS and out["foreign_15d"] > 0
    return out


# ---------------------------------------------------------------- fundamentals (from the PSX page copy the app already holds)
def _dividend_yield(f, price):
    """Cash dividend of the last 12 months as % of the price, read from the PSX payout list ("25% (D)" = 25% of face value)."""
    if not price:
        return None
    face = f.get("face_value") or 10.0
    cutoff = now_pkt().date() - timedelta(days=400)
    total, seen = 0.0, 0
    from .psx_source import _eod_date
    for p in (f.get("payouts") or [])[:8]:
        det = p.get("details") or ""
        if not re.search(r"\(\s*D\s*\)", det):
            continue
        m = re.match(r"\s*([\d.]+)\s*%", det)
        if not m:
            continue
        d = _eod_date(p.get("date"))
        if d and d < cutoff.isoformat():
            continue
        if not d and seen >= 4:
            continue
        total += float(m.group(1)) / 100.0 * face
        seen += 1
    return round(total / price * 100, 2) if total else 0.0


def fundamentals(symbol, price=None, fetch=False):
    """{pe, dividend_yield, strong, known}: from the PSX company page copy held by the app (cached for hours). `fetch` allows a fresh download."""
    from . import stockview
    sym = symbol.upper()
    f = None
    try:
        if fetch:
            f = stockview.company(sym)
        else:
            c = db.get_kv("stk:" + sym)
            f = c["data"] if c and isinstance(c, dict) else None
    except Exception:
        f = None
    if not f:
        return {"known": False, "pe": None, "dividend_yield": None, "strong": False}
    pe = f.get("pe")
    y = _dividend_yield(f, price or f.get("price"))
    return {"known": True, "pe": pe, "dividend_yield": y, "strong": bool(pe and 0 < pe < PE_LOW and y is not None and y >= YIELD_HIGH)}


# ---------------------------------------------------------------- the three horizon tests
def _tech(bars):
    closes = [b["c"] for b in bars]
    n = len(closes)
    out = {"n": n, "price": closes[-1] if closes else None, "sma20": ind.sma(closes, 20), "sma50": ind.sma(closes, 50), "sma200": ind.sma(closes, 200),
           "rsi": None, "rsi_bounce": False, "macd_cross": False, "ma20_breakout": False, "atr": None}
    if n >= 16:
        rs = ind.rsi_series(closes)
        if rs:
            out["rsi"] = round(rs[-1], 1)
            out["rsi_bounce"] = len(rs) >= 2 and rs[-1] < 40 and rs[-1] > rs[-2]
    if n >= 24:
        sma_now = sum(closes[-20:]) / 20
        out["ma20_breakout"] = closes[-1] > sma_now and any(closes[-1 - k] <= sum(closes[-20 - k:-k]) / 20 for k in (1, 2, 3))
        h = [ind.macd_full(closes[:n - k])[2] for k in (0, 1, 2)]
        out["macd_cross"] = h[0] is not None and h[0] > 0 and any(x is not None and x <= 0 for x in h[1:])
    from . import topstocks                       # imported here: topstocks needs the scanner, and the scanner needs this module
    out["atr"], out["atr_est"] = topstocks._atr_pct(bars)
    return out


def _short_stop_pct(atr):
    if atr is None:
        return HORIZONS["short"]["stop"]
    return round(min(max(1.5 * atr, SHORT_STOP_MIN), SHORT_STOP_MAX), 1)


def plan(horizon, entry, atr=None, cfg=None):
    """The exit plan of a horizon for a buy at `entry`: {horizon, label, entry, target, target_pct, stop, stop_pct, trail_pct, reward_risk, text}.
    Short-term stops are 1.5 x the 20-day range (2.5%-4%) unless the profile set its own number; medium and long stops trail the highest price."""
    t, s, tr = cfg_levels(horizon, cfg)
    if horizon == "short" and not (cfg or {}).get("hz_short_stop"):
        s = _short_stop_pct(atr)
    target = round(entry * (1 + t / 100.0) + 1e-9, 2)
    stop = max(round(entry * (1 - s / 100.0) + 1e-9, 2), 0.01)
    rr = round((target - entry) / (entry - stop), 2) if entry > stop else None
    h = HORIZONS[horizon]
    text = (f"Sell at PKR {target:,.2f} (+{t:g}%). " + (f"Stop {s:g}% below the highest price since the buy, starting at PKR {stop:,.2f}." if tr
                                                          else f"Stop-loss at PKR {stop:,.2f} (-{s:g}%)."))
    return {"horizon": horizon, "label": h["label"], "span": h["span"], "entry": round(entry, 2), "target": target, "target_pct": round(t, 1),
            "stop": stop, "stop_pct": round(s, 1), "trail_pct": tr, "reward_risk": rr, "text": text}


def _money(v):
    return f"PKR {abs(v) / 1e6:,.1f}M"


def _short(tech, fl):
    why, miss = [], []
    if tech["rsi_bounce"]:
        why.append(f"RSI bounce (RSI {tech['rsi']:g}, under 40 and turning up)")
    if tech["macd_cross"]:
        why.append("MACD just crossed above its signal line")
    if tech["ma20_breakout"]:
        if fl["known"] and fl["inflow_5d"] is not None and fl["inflow_5d"] > 0:
            why.append(f"20-day average breakout with institutions buying {fl['sector']} ({_money(fl['inflow_5d'])} over the last 5 days)")
        else:
            miss.append("20-day average breakout, but " + ("no institutional inflow into the sector over the last 5 days" if fl["known"] else "no NCCPL flow data to confirm it"))
    ok = bool(why)
    if not ok and not miss:
        miss.append("no RSI bounce, MACD cross or 20-day breakout right now")
    trig, tp = [], None
    if not ok:
        trig.append("RSI turns up from below 40, or the MACD crosses above its signal line")
        if tech["sma20"] and tech["price"] and tech["price"] < tech["sma20"]:
            tp = round(tech["sma20"], 2)
            trig.append(f"or a close above the 20-day average (PKR {tp:,.2f}) with institutions buying the sector")
    return ok, why, miss, tp, ("Buy now: " + "; ".join(why)) if ok else "Wait for: " + " ".join(trig)


def _medium(tech, fl):
    why, miss, tp = [], [], None
    p, s50, s200 = tech["price"], tech["sma50"], tech["sma200"]
    if s200 is None:
        miss.append(f"only {tech['n']} stored days; the 200-day average needs 200 (run the history backfill)")
    elif s50 is None:
        miss.append("not enough stored days for the 50-day average")
    elif p > s50 and p > s200:
        why.append(f"price {p:,.2f} is above its 50-day ({s50:,.2f}) and 200-day ({s200:,.2f}) averages")
    else:
        miss.append("price is below its " + ("50-day" if p <= s50 else "200-day") + " average")
        tp = round(s50 if p <= s50 else s200, 2)
    if fl["sustained"]:
        why.append(f"institutions have bought {fl['sector']} on {fl['positive_days']} of the last {fl['days']} days ({_money(fl['inst_15d'])})")
    elif fl["known"]:
        miss.append(f"no sustained institutional accumulation in {fl['sector']} ({fl['positive_days']} buying days of {fl['days']})" if fl["days"] >= MIN_FLOW_DAYS
                    else f"only {fl['days']} days of NCCPL data saved (needs {MIN_FLOW_DAYS}+)")
    else:
        miss.append("no NCCPL flow data for the sector")
    ok = not miss
    return ok, why, miss, tp, ("Buy now: trend and accumulation agree" if ok else
                               "Wait for: " + ("a close above PKR %s (50/200-day average) " % f"{tp:,.2f}" if tp else "") + "and sustained institutional buying of the sector")


def _long(sym_row, fund, fl):
    why, miss = [], []
    member = []
    if sym_row.get("in_kse30"):
        member.append("KSE-30")
    if sym_row.get("in_psxdiv20"):
        member.append("PSX Dividend 20")
    quality = bool(member) or fund["strong"]
    if member:
        why.append("member of " + " and ".join(member))
    if fund["strong"]:
        why.append(f"strong fundamentals: P/E {fund['pe']:g}, dividend yield {fund['dividend_yield']:g}%")
    if not quality:
        miss.append("not in the KSE-30 or PSX Dividend 20" + ("" if fund["known"] else " and the PSX company page has not been read yet (open Stock Detail)")
                    + (f"; P/E {fund['pe']:g}, yield {fund['dividend_yield']:g}% are not strong enough" if fund["known"] and fund["pe"] else ""))
    if fl["foreign_buying"]:
        why.append(f"foreign corporates are net buyers of {fl['sector']} ({_money(fl['foreign_15d'])} over {fl['days']} days)")
    else:
        miss.append("foreign corporates are not net buyers of the sector" if fl["known"] and fl["days"] >= MIN_FLOW_DAYS
                    else "no (or too little) NCCPL foreign-flow data for the sector")
    ok = quality and bool(fl["foreign_buying"])
    return ok, why, miss, None, ("Accumulate now (in parts): " + "; ".join(why)) if ok else "Wait for: a core-quality stock with foreign corporates buying its sector"


def classify(symbol, comp=None, price=None, cfg=None, fetch_fund=False):
    """Everything the horizon cards and lists show for one stock. Never raises for a stock without history: it just fits nothing."""
    sym = symbol.upper()
    comp = comp or db.row("SELECT * FROM companies WHERE symbol=?", (sym,)) or {}
    bars, _ = xmlstore.load_history(sym)
    price = price or (pkr(comp["price_p"]) if comp.get("price_p") else (bars[-1]["c"] if bars else None))
    out = {"symbol": sym, "price": price, "horizon": None, "label": None, "fit": None, "reasons": [], "also": [], "cards": {}, "plan": None,
           "bars": len(bars), "sector": None}
    if not price:
        return out
    tech = _tech(bars) if bars else {"n": 0, "price": price, "sma20": None, "sma50": None, "sma200": None, "rsi": None, "rsi_bounce": False,
                                      "macd_cross": False, "ma20_breakout": False, "atr": None, "atr_est": False}
    tech["price"] = price
    fl = flow_view(comp.get("sector"))
    fund = fundamentals(sym, price, fetch=fetch_fund)
    out["sector"], out["flow"], out["fundamentals"] = fl["sector"], fl, fund
    tests = {"short": _short(tech, fl), "medium": _medium(tech, fl), "long": _long(comp, fund, fl)}
    for h in HORIZONS:
        ok, why, miss, tp, trig = tests[h]
        entry = price if ok or not tp else tp
        pl = plan(h, entry, tech["atr"], cfg)
        out["cards"][h] = {**pl, "ok": ok, "status": "setup" if ok else "watching", "why": why, "missing": miss, "buy_trigger": trig,
                           "trigger_price": tp, "entry_now": price}
    fits = [h for h in ORDER if tests[h][0]]
    if fits:
        out["horizon"], out["fit"] = fits[0], "full"
        out["also"] = fits[1:]
        out["reasons"] = tests[fits[0]][1]
    else:
        out["horizon"], out["fit"] = "short", "partial"
        out["reasons"] = ["No horizon set-up is complete; shown with the short-term plan (smallest target, tightest stop)"]
    out["label"] = HORIZONS[out["horizon"]]["label"]
    out["plan"] = plan(out["horizon"], price, tech["atr"], cfg)
    out["tech"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tech.items() if k in ("n", "sma20", "sma50", "sma200", "rsi", "atr")}
    return out


def cached(symbol):
    """classify() for one stock, kept for 5 minutes (the portfolio asks for it on every refresh)."""
    key = ("one", symbol.upper())
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    out = classify(symbol)
    _cache[key] = (time.time(), out)
    return out


def slim(c):
    """The part of a classification a list row needs."""
    p = c["plan"]
    return {"horizon": c["horizon"], "label": c["label"], "fit": c["fit"], "also": c["also"], "reason": (c["reasons"] or [""])[0],
            "entry": p and p["entry"], "target": p and p["target"], "target_pct": p and p["target_pct"], "stop": p and p["stop"], "stop_pct": p and p["stop_pct"],
            "trail_pct": p and p["trail_pct"], "reward_risk": p and p["reward_risk"]}


def classify_all(cfg=None):
    """{symbol: slim classification} for every company with a price. Kept for 5 minutes (reading every stock's history is not free)."""
    key = ("all", tuple(sorted((k, v) for k, v in (cfg or {}).items() if k.startswith("hz_"))))      # only the plan numbers change the answer
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    out = {}
    for c in db.rows("SELECT * FROM companies WHERE price_p>0"):
        try:
            out[c["symbol"]] = slim(classify(c["symbol"], comp=c, cfg=cfg))
        except Exception:
            continue
    _cache[key] = (time.time(), out)
    return out


# ---------------------------------------------------------------- what a held position is doing
def effective_stop(h):
    """The stop that applies now (PKR): the saved stop, or for trailing plans the larger of it and highest price since the buy minus the trail."""
    stop = pkr(h["stop_p"]) if h.get("stop_p") else None
    if h.get("trail_pct") and h.get("peak_p"):
        trailed = round(pkr(h["peak_p"]) * (1 - h["trail_pct"] / 100.0), 2)
        stop = max(stop or 0.0, trailed)
    return stop


def exit_status(h, price, trend_ok=True):
    """('stop' | 'near_target' | 'target' | 'hold' | 'weak' | None, label) for a holding row (db row) at `price` (PKR)."""
    stop, target = effective_stop(h), pkr(h["target_p"]) if h.get("target_p") else None
    if not stop and not target:
        return None, None
    if stop and price and price <= stop:
        return "stop", "Stop Triggered"
    if target and price and price >= target:
        return "target", "Target Reached"
    entry = pkr(h["cost_p"]) / h["shares"] if h["shares"] else None
    if target and entry and price and target > entry and price >= entry + NEAR_TARGET * (target - entry):
        return "near_target", "Near Target"
    return ("hold", "Hold - Trend Intact") if trend_ok else ("weak", "Hold - Trend Weak")


def trend_ok(symbol, horizon):
    """Is the stock's trend still intact for its horizon? Short: above the 20-day average. Medium and long: above the 50-day average."""
    bars, _ = xmlstore.load_history(symbol)
    closes = [b["c"] for b in bars]
    n = 20 if horizon in (None, "short") else 50
    s = ind.sma(closes, n)
    return True if s is None else closes[-1] >= s


def track_peaks():
    """Raise each trailing position's highest-price mark when the quote is fresh. Called every minute; never lowers a mark."""
    from .util import age_minutes
    n = 0
    for h in db.rows("SELECT h.profile_id, h.symbol, h.peak_p, c.price_p px, c.quote_updated qu FROM holdings h JOIN companies c ON c.symbol=h.symbol WHERE h.trail_pct IS NOT NULL"):
        age = age_minutes(h["qu"])
        if h["px"] and age is not None and age <= 20 and h["px"] > (h["peak_p"] or 0):
            with db.tx() as c:
                c.execute("UPDATE holdings SET peak_p=? WHERE profile_id=? AND symbol=?", (h["px"], h["profile_id"], h["symbol"]))
            n += 1
    return n
