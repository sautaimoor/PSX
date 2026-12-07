"""Horizon engine: gives every stock ONE primary holding horizon and the exit plan that goes with it.

  SHORT-TERM  (2-10 days, swing)      an active technical trigger today: Breakout + High Vol (up on 2x its usual volume), Pullback in Uptrend (down
                                      today while most moving averages still say buy), a MACD cross, or an RSI bounce (RSI under 40 and turning up).
                                      Target +6%, stop -2.5% (or 1.5 x the 20-day average range, kept between 2.5% and 4%).
  MEDIUM-TERM (2-8 weeks, positional) price above its 50-day average, RSI between 50 and 70, and either net institutional buying of the sector over the
                                      last 1-5 saved NCCPL days or a 20-day price gain of more than 5%.   Target +15%, trailing stop 5% below the highest price.
  LONG-TERM   (3+ months, core)       a KSE-30 member, or a dividend yield of 6% or more, or a P/E between 0 and 10 (PSX company page), AND the price above
                                      its 200-day average (its 50-day average while fewer than 200 days are stored).   Target +25%, trailing stop 8%.

A stock can fit more than one; the primary horizon is the rarest one it fits (long, then medium, then short), and `also` lists the rest.
A stock that fits none gets the short-term plan flagged as "early" (`fit` = "partial"): no specific trigger fired, so it has the smallest target and
the tightest stop. Every figure is read from stored prices, NCCPL flow data and the PSX company page; none of it is a forecast or investment advice.
"""
import re
import time
from datetime import timedelta
from . import config, db, indicators as ind, nccpl, xmlstore
from .util import iso, now_pkt, parse_iso, pkr, age_minutes

HORIZONS = {
    "short": {"label": "Short-Term", "span": "2-10 days (swing)", "target": 6.0, "stop": 2.5, "trail": None, "stage2_trail": 2.5},
    "medium": {"label": "Medium-Term", "span": "2-8 weeks (positional)", "target": 15.0, "stop": 5.0, "trail": 5.0, "stage2_trail": 5.0},
    "long": {"label": "Long-Term", "span": "3+ months (core)", "target": 25.0, "stop": 8.0, "trail": 8.0, "stage2_trail": 8.0},
}
ORDER = ("long", "medium", "short")            # which fit becomes the primary one
SHORT_STOP_MIN, SHORT_STOP_MAX = 2.5, 4.0
MIN_FLOW_DAYS = 5                              # fewest saved NCCPL days that can say anything about a 15-day accumulation
SUSTAINED_SHARE = 0.6                          # share of the days that must be net buying for the accumulation to count as sustained
PE_LOW, YIELD_HIGH = 10.0, 6.0
MED_RSI = (50.0, 70.0)                        # the medium-term RSI band
MED_MOM = 5.0                                 # ... or a 20-day price gain over this many percent
HIGH_VOL = 2.0                                # "Breakout + High Vol": today's volume this many times its 20-day average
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


def stage2_trail_pct(horizon, cfg=None):
    """Dynamic trailing stop % used in Stage 2 (after Stage 1 partial take-profit locks 50% gain): 2.5% Short, 5% Medium, 8% Long by default."""
    base = HORIZONS[horizon]
    cfg = cfg or {}
    try:
        v = cfg.get(f"hz_{horizon}_trail")
        if v not in (None, "") and float(v) > 0:
            return float(v)
    except (TypeError, ValueError):
        pass
    return float(base.get("stage2_trail") or base.get("trail") or base["stop"])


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
    low_pe, high_yield = bool(pe and 0 < pe <= PE_LOW), bool(y is not None and y >= YIELD_HIGH)
    return {"known": True, "pe": pe, "dividend_yield": y, "low_pe": low_pe, "high_yield": high_yield, "strong": low_pe or high_yield}


FUND_FRESH_DAYS = 7                            # a stored PSX company page younger than this is good enough for yield and P/E
FUND_RETRY_HOURS = 6                           # after a failed read the stock is left alone this long


def warm_fundamentals(limit=3):
    """Read the PSX company page of a few stocks that have none stored (KSE-30 first, then KSE-100, then the rest), so the Long-Term test can see
    their dividend yield and P/E without anyone opening Stock Detail. Called every minute by the scheduler; `limit` stocks at most each time.
    Returns the number read. Does nothing in demo mode."""
    if config.demo_mode():
        return 0
    from . import stockview
    n = 0
    for r in db.rows("SELECT symbol FROM companies WHERE price_p>0 ORDER BY in_kse30 DESC, in_kse100 DESC, symbol"):
        sym = r["symbol"]
        have = db.get_kv("stk:" + sym)
        age = age_minutes(have.get("ts")) if isinstance(have, dict) else None
        if age is not None and age < FUND_FRESH_DAYS * 1440:
            continue
        tried = age_minutes(db.get_kv("fund_try:" + sym, None))
        if tried is not None and tried < FUND_RETRY_HOURS * 60:
            continue
        db.set_kv("fund_try:" + sym, iso())
        try:
            stockview.company(sym, force=True)
            n += 1
        except Exception:
            pass
        if n >= limit:
            break
    if n:
        clear_cache()
    return n


# ---------------------------------------------------------------- the three horizon tests
def _tech(bars, comp=None):
    closes = [b["c"] for b in bars]
    n = len(closes)
    out = {"n": n, "price": closes[-1] if closes else None, "sma20": ind.sma(closes, 20), "sma50": ind.sma(closes, 50), "sma200": ind.sma(closes, 200),
           "rsi": None, "rsi_bounce": False, "macd_cross": False, "ma20_breakout": False, "atr": None,
           "mom20": (closes[-1] / closes[-21] - 1) * 100 if n > 21 and closes[-21] else None,
           "chg": None, "rvol": None, "uptrend": False, "high_vol_breakout": False, "pullback": False}
    comp = comp or {}
    out["chg"] = comp.get("change_pct")
    vols = [b["v"] for b in bars if not b["provisional"] and b.get("v")][-20:]
    if comp.get("volume") and len(vols) >= 5:
        out["rvol"] = round(comp["volume"] / (sum(vols) / len(vols)), 2)
    try:
        from . import signals
        sg = signals.best(comp["symbol"]) if comp.get("symbol") else None
    except Exception:
        sg = None
    if sg:
        mb, ms = sg.get("ma_buy") or 0, sg.get("ma_sell") or 0
        out["uptrend"] = bool(mb + ms) and mb / (mb + ms) >= 0.6
    out["high_vol_breakout"] = bool(out["chg"] is not None and out["chg"] > 0 and (out["rvol"] or 0) >= HIGH_VOL)
    out["pullback"] = bool(out["chg"] is not None and out["chg"] < 0 and out["uptrend"])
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
    """An active technical trigger today. (ok, why, missing, trigger price, text)"""
    why, miss = [], []
    if tech.get("high_vol_breakout"):
        why.append(f"Breakout + High Vol (up {tech['chg']:+.1f}% today on {tech['rvol']:.1f}x its usual volume)")
    if tech["rsi_bounce"]:
        why.append(f"RSI bounce (RSI {tech['rsi']:g}, under 40 and turning up)")
    if tech.get("pullback"):
        why.append(f"Pullback in Uptrend (down {tech['chg']:+.1f}% today while most moving averages still say buy)")
    if tech["macd_cross"]:
        why.append("MACD just crossed above its signal line")
    ok = bool(why)
    if not ok:
        miss.append("no specific trigger today: no high-volume breakout, RSI bounce, pullback in an uptrend or MACD cross")
    trig, tp = [], None
    if not ok:
        trig.append("a rise on 2x its usual volume, RSI turning up from below 40, a dip in an uptrend, or the MACD crossing above its signal line")
        if tech["sma20"] and tech["price"] and tech["price"] < tech["sma20"]:
            tp = round(tech["sma20"], 2)
    return ok, why, miss, tp, ("Buy now: " + "; ".join(why)) if ok else "Wait for: " + " ".join(trig)


def _medium(tech, fl):
    """Price above the 50-day average, RSI 50-70, and institutions buying the sector (1-5 days) or a 20-day gain over 5%."""
    why, miss, tp = [], [], None
    p, s50, rsi, mom = tech["price"], tech["sma50"], tech["rsi"], tech.get("mom20")
    if s50 is None:
        miss.append(f"only {tech['n']} stored days; the 50-day average needs 50 (run the history backfill)")
    elif p > s50:
        why.append(f"price {p:,.2f} is above its 50-day average ({s50:,.2f})")
    else:
        miss.append("price is below its 50-day average")
        tp = round(s50, 2)
    if rsi is None:
        miss.append("RSI not available yet")
    elif MED_RSI[0] <= rsi <= MED_RSI[1]:
        why.append(f"RSI {rsi:g} is in the {MED_RSI[0]:g}-{MED_RSI[1]:g} band")
    else:
        miss.append(f"RSI {rsi:g} is outside the {MED_RSI[0]:g}-{MED_RSI[1]:g} band")
    inflow = fl["known"] and fl["inflow_5d"] is not None and fl["inflow_5d"] > 0
    gain = mom is not None and mom > MED_MOM
    if inflow:
        why.append(f"institutions are net buyers of {fl['sector']} ({_money(fl['inflow_5d'])} over the last 5 saved days)")
    if gain:
        why.append(f"the price is up {mom:.1f}% over 20 days")
    if not (inflow or gain):
        miss.append("no institutional inflow into the sector over 1-5 days and no 20-day gain over %g%%" % MED_MOM
                    + ("" if fl["known"] else " (no NCCPL data for the sector)"))
    ok = not miss
    return ok, why, miss, tp, ("Buy now: trend, RSI and money flow agree" if ok else
                               "Wait for: " + ("a close above PKR %s (the 50-day average), " % f"{tp:,.2f}" if tp else "") + "RSI of 50-70 and institutional buying or a 20-day gain over 5%")


def _long(sym_row, fund, fl, tech=None):
    """A quality reason (KSE-30, yield 6%+, P/E 0-10) AND the price above the 200-day average (the 50-day while under 200 days are stored)."""
    why, miss = [], []
    tech = tech or {}
    if sym_row.get("in_kse30"):
        why.append("member of the KSE-30")
    if sym_row.get("in_psxdiv20"):
        why.append("member of the PSX Div-20")
    if fund.get("high_yield") or (fund.get("strong") and (fund.get("dividend_yield") or 0) >= YIELD_HIGH):
        why.append(f"dividend yield {fund['dividend_yield']:g}%")
    if fund.get("low_pe") or (fund.get("strong") and fund.get("pe") and 0 < fund["pe"] <= PE_LOW):
        why.append(f"P/E {fund['pe']:g}")
    if not why:
        miss.append("not a KSE-30 member" + (f"; yield {fund['dividend_yield']:g}% and P/E {fund['pe']:g} are not strong enough" if fund.get("known") and fund.get("pe") is not None and fund.get("dividend_yield") is not None
                                              else "; the PSX company page has not been read yet, so yield and P/E are unknown (open Stock Detail)"))
    p, s200, s50 = tech.get("price"), tech.get("sma200"), tech.get("sma50")
    if p is None:
        miss.append("no price")
    elif s200 is not None:
        (why if p > s200 else miss).append(f"price {p:,.2f} is above its 200-day average ({s200:,.2f})" if p > s200 else "price is below its 200-day average")
    elif s50 is not None:
        (why if p > s50 else miss).append(f"price {p:,.2f} is above its 50-day average ({s50:,.2f}); fewer than 200 days are stored" if p > s50 else "price is below its 50-day average")
    else:
        miss.append(f"only {tech.get('n', 0)} stored days; at least 50 are needed for a trend check (run the history backfill)")
    ok = not miss
    return ok, why, miss, None, ("Accumulate now (in parts): " + "; ".join(why)) if ok else "Wait for: a quality stock (KSE-30, yield 6%+ or P/E under 10) trading above its long average"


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
    tech = _tech(bars, comp) if bars else {"n": 0, "price": price, "sma20": None, "sma50": None, "sma200": None, "rsi": None, "rsi_bounce": False,
                                      "macd_cross": False, "ma20_breakout": False, "atr": None, "atr_est": False, "mom20": None, "chg": None, "rvol": None,
                                      "uptrend": False, "high_vol_breakout": False, "pullback": False}
    tech["price"] = price
    fl = flow_view(comp.get("sector"))
    fund = fundamentals(sym, price, fetch=fetch_fund)
    out["sector"], out["flow"], out["fundamentals"] = fl["sector"], fl, fund
    tests = {"short": _short(tech, fl), "medium": _medium(tech, fl), "long": _long(comp, fund, fl, tech)}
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
        out["reasons"] = ["Short-Term (early): no specific trigger fired today, so this shows the short-term plan (smallest target, tightest stop)"]
    out["label"] = HORIZONS[out["horizon"]]["label"] + ("" if out["fit"] == "full" else " (early)")        # "early" only when no trigger fired
    out["plan"] = plan(out["horizon"], price, tech["atr"], cfg)
    out["tech"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tech.items() if k in ("n", "sma20", "sma50", "sma200", "rsi", "atr")}
    return align(out, verdict_of(sym))


def cached(symbol):
    """classify() for one stock, kept for 5 minutes (the portfolio asks for it on every refresh)."""
    key = ("one", symbol.upper())
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    out = classify(symbol)
    _cache[key] = (time.time(), out)
    return out


BUY_VERDICTS = ("BUY", "STRONG BUY")
WATCH_LABELS = {"long": "Watchlist (Value)", "medium": "Watchlist (Trend)", "short": "Watchlist (Swing)"}


def align(c, verdict):
    """A copy of a classification (full or slim) tied to the stock's verdict. A horizon badge is only active while the verdict is BUY or STRONG BUY;
    with NEUTRAL, SELL, STRONG SELL or no verdict the stock is a watchlist name: it keeps its plan and levels (what it would be if bought) but not
    the green Long-Term / Medium-Term / Short-Term tag, so nobody buys it before the trigger. Safe to call again with a newer verdict."""
    c = dict(c)
    base = c.get("base_label") or c.get("label")
    active = verdict in BUY_VERDICTS
    c.update(base_label=base, verdict=verdict, active=active)
    if c.get("horizon") is None:
        return c
    if active:
        c["label"], c["watch_note"] = base, None
    else:
        c["label"] = WATCH_LABELS[c["horizon"]] if c.get("fit") == "full" else "Watchlist"
        c["watch_note"] = "Wait for a BUY or STRONG BUY verdict (now %s) before buying this" % (verdict or "not available yet")
    if c.get("cards"):
        cards = {}
        for h, cd in c["cards"].items():
            cards[h] = dict(cd, status="wait") if (not active and cd.get("status") == "setup") else dict(cd, status="setup" if cd.get("ok") else "watching")
        c["cards"] = cards
    return c


def verdict_of(symbol):
    from . import signals
    try:
        return (signals.best(symbol) or {}).get("verdict")
    except Exception:
        return None


def slim(c):
    """The part of a classification a list row needs."""
    p = c["plan"]
    return {"horizon": c["horizon"], "label": c["label"], "base_label": c.get("base_label") or c["label"], "fit": c["fit"], "also": c["also"],
            "reason": (c["reasons"] or [""])[0], "verdict": c.get("verdict"), "active": c.get("active"), "watch_note": c.get("watch_note"),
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
    if h.get("target_hit"):
        return ("hold", "Stage 2 · Trailing Winner") if trend_ok else ("weak", "Stage 2 · Trail Weak")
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
