"""Top-10 lists for the Stock Detail page.

Five ways to rank the market, all from data the app already stores:
  setups       "Best set-ups": a blended 0-100 score for stocks that trade enough to be bought and sold easily (see below);
               stocks with a SELL signal are left out, and so is any stock that traded under PKR 5 million in the session
  speculative  the same score for the stocks that did not reach PKR 5 million of turnover: thin, easy to get stuck in
  traded       highest share volume in the latest PSX session
  gainers      biggest rise in the latest PSX session
  losers       biggest fall in the latest PSX session

Blended score (0-100) = 65% technicals + 20% liquidity + 15% NCCPL sector flow
  technicals  the auto-buy score without its volatility part: moving-average agreement, RSI, MACD and 20-day momentum
              (and its "do not chase a stock already up 5% today" penalty), scaled to 0-100
  liquidity   half today's turnover (price x volume; 0 points at PKR 5M, 100 at PKR 200M, on a log scale) and half the
              relative volume (today's volume against the 20-day average: 0 points at 0.5x, 100 at 2x)
  flow        the stock's NCCPL sector: the 5-day net PKR of institutions (mutual funds, foreign corporates, banks/DFIs, insurance)
              in the regular market, against the biggest sector move (50 = no net buying or selling; no NCCPL data = 50)
Everything here is for learning: nothing buys or sells because of it, and it cannot promise profit.
"""
import math
import statistics
import time
from . import db, horizon, indicators as ind, nccpl, risk, scanner, signals, universe, xmlstore
from .util import pkr

KINDS = {
    "setups": ("Best set-ups", "Blended 0-100 score: 65% technicals, 20% liquidity, 15% NCCPL sector flow. Only stocks that traded at least PKR 5M today; stocks with a SELL signal are left out."),
    "speculative": ("Speculative / Low Vol", "Set-ups in stocks that traded under PKR 5M today. They can be hard to sell, so they are kept apart from the best set-ups. Risk is always High."),
    "traded": ("Most traded", "Highest number of shares traded in the latest PSX session."),
    "gainers": ("Top gainers", "Biggest price rise in the latest PSX session."),
    "losers": ("Top losers", "Biggest price fall in the latest PSX session."),
}
LIMIT = 10
_CACHE_SECONDS = 300
_cache = {}

WEIGHTS = {"technicals": 65, "liquidity": 20, "flow": 15}
TECH_MAX = 80.0                    # scanner.score without the volatility part: 30 (moving averages) + 20 (RSI) + 10 (MACD) + 20 (momentum)
FLOOR = risk.SCREEN_FLOOR          # PKR 5,000,000 of turnover
TURNOVER_TOP = 200_000_000         # turnover that earns the full liquidity points
STOP_MULT, STOP_MIN, STOP_MAX = 1.5, 2.0, 7.5     # stop = 1.5 x the 20-day average daily range, kept between 2% and 7.5% (PSX's daily limit is 7.5%)


# ---------------- small helpers ----------------
def money(x, sign=False):
    """'PKR 42.5M' (or '+PKR 12.4M' / '-PKR 3.1M' with sign=True)."""
    x = float(x or 0)
    a = abs(x)
    body = f"{a / 1e9:.2f}B" if a >= 1e9 else f"{a / 1e6:.1f}M" if a >= 1e6 else f"{a / 1e3:.0f}K"
    s = "+" if sign and x > 0 and round(a) else "-" if sign and x < 0 and round(a) else ""
    return f"{s}PKR {body}"


def _clamp(x, lo=0.0, hi=100.0):
    return max(lo, min(hi, x))


# ---------------- what the stored history says about one stock ----------------
def _atr_pct(bars, n=20):
    """(average daily range over the last n sessions as % of the last close, estimated?). Uses high/low where stored, else close-to-close moves."""
    recent = bars[-(n + 1):]
    if len(recent) < n + 1 or not recent[-1]["c"]:
        return None, False
    trs, est = [], False
    for prev, b in zip(recent, recent[1:]):
        if b.get("h") and b.get("l"):
            trs.append(max(b["h"] - b["l"], abs(b["h"] - prev["c"]), abs(b["l"] - prev["c"])))
        else:
            trs.append(abs(b["c"] - prev["c"]))
            est = True
    return statistics.fmean(trs) / recent[-1]["c"] * 100, est


def _trigger(closes, rvol, sig, chg=None, flow_pts=50.0):
    """A 2-4 word plain-English reason the stock is on the list. The first rule that fits wins:

    Breakout + High Vol    up today and trading at 2x its usual volume or more
    Oversold Bounce        RSI under 40 and turning up
    Pullback in Uptrend    down today while most moving averages still say buy
    Quiet Accumulation     institutions are buying the sector (sector-flow score 65+) while the stock's own volume is below its average
    20MA Breakout (+ Vol)  just moved above its 20-day average
    MACD Cross             MACD just crossed above its signal line
    then Uptrend Intact / Momentum Build / Early Set-up
    """
    n = len(closes)
    mb, ms = sig.get("ma_buy") or 0, sig.get("ma_sell") or 0
    uptrend = bool(mb + ms) and mb / (mb + ms) >= 0.6
    rs = ind.rsi_series(closes) if n >= 16 else []
    if chg is not None and chg > 0 and (rvol or 0) >= 2.0:
        return "Breakout + High Vol"
    if len(rs) >= 2 and rs[-1] < 40 and rs[-1] > rs[-2]:
        return "Oversold Bounce"
    if chg is not None and chg < 0 and uptrend:
        return "Pullback in Uptrend"
    if flow_pts >= 65 and rvol is not None and rvol < 1.0:
        return "Quiet Accumulation"
    if n >= 24:
        sma_now = sum(closes[-20:]) / 20
        if closes[-1] > sma_now and any(closes[-1 - k] <= sum(closes[-20 - k:-k]) / 20 for k in (1, 2, 3)):
            return "20MA Breakout + Vol" if (rvol or 0) >= 1.3 else "20MA Breakout"
        h = [ind.macd_full(closes[:n - k])[2] for k in (0, 1, 2)]
        if h[0] is not None and h[0] > 0 and any(x is not None and x <= 0 for x in h[1:]):
            return "MACD Cross"
    if uptrend:
        return "Uptrend Intact"
    return "Momentum Build" if n >= 21 and closes[-1] > closes[-21] else "Early Set-up"


def _stats(sym):
    bars, _ = xmlstore.load_history(sym)
    closes = [b["c"] for b in bars]
    mom = (closes[-1] / closes[-21] - 1) * 100 if len(closes) > 21 and closes[-21] else None
    vols = [b["v"] for b in bars if not b["provisional"] and b.get("v")][-20:]
    atr, est = _atr_pct(bars)
    return {"closes": closes, "mom20": mom, "avg_vol": sum(vols) / len(vols) if len(vols) >= 5 else None,
            "vol20": ind.volatility_pct(closes, 20), "sma20": ind.sma(closes, 20), "atr20": atr, "atr_est": est}


def stop_distance(st):
    """(stop-loss distance in % below the price, how it was worked out): 1.5 x the 20-day average daily range, kept between 2% and 7.5%."""
    if st["atr20"] is not None:
        pct = _clamp(STOP_MULT * st["atr20"], STOP_MIN, STOP_MAX)
        basis = f"{STOP_MULT:g} x the 20-day average daily range ({st['atr20']:.1f}%)" + (", estimated from closing prices" if st["atr_est"] else "")
    else:
        pct, basis = 4.0, "a default 4%: fewer than 21 days of prices are stored"
    return round(pct, 1), basis                          # the percentage shown is the percentage used for the price


# ---------------- scoring pieces ----------------
def _liquidity_points(turnover, rvol):
    t = _clamp(math.log10(max(turnover, 1) / FLOOR) / math.log10(TURNOVER_TOP / FLOOR) * 100) if turnover > 0 else 0.0
    if rvol is None:
        return round(t, 1)
    return round(0.5 * t + 0.5 * _clamp((rvol - 0.5) / 1.5 * 100), 1)


def _flow_for(c, flows, maxabs):
    """The NCCPL view of one stock's sector: (points 0-100, details for the screen).
    Incorporates Futures (FUT) divergence: flags Leveraged Retail Crowding (-10 flow pts warning)
    and boosts (+10 flow pts) when REG institutional inflow aligns with Broker Prop / Overseas FUT inflow."""
    code, short = nccpl.sector_for(c["sector"])
    d = {"sector": short, "nccpl_sector": nccpl.NCCPL_SECTORS.get(code), "code": code, "available": bool(flows["available"]), "days": flows["days_used"],
         "days_wanted": flows["days_wanted"], "inst": None, "retail": None, "inst_label": "No data", "retail_label": "No data", "tone": "none",
         "inst_bar": 0, "retail_bar": 0, "foreign_smart": None, "local_inst": None, "broker_prop": None,
         "implied_buy_px": None, "fut_retail": None, "fut_smart": None,
         "fut_signal": "neutral", "fut_crowding": False, "fut_aligned": False, "fut_note": ""}
    if not flows["available"]:
        return 50.0, d
    sec = flows["sectors"].get(code) or {"inst": 0.0, "retail": 0.0}
    inst, retail = sec["inst"], sec["retail"]
    big = max(abs(inst), abs(retail), 1.0)
    crowding = bool(sec.get("fut_crowding"))
    aligned = bool(sec.get("fut_aligned"))
    d.update(
        inst=inst, retail=retail, inst_label=money(inst, True), retail_label=money(retail, True),
        tone="up" if inst > 0 else "down" if inst < 0 else "flat",
        inst_bar=round(abs(inst) / big * 100), retail_bar=round(abs(retail) / big * 100),
        foreign_smart=sec.get("foreign_smart"), local_inst=sec.get("local_inst"), broker_prop=sec.get("broker_prop"),
        implied_buy_px=sec.get("implied_buy_px"),
        fut_retail=sec.get("fut_retail"), fut_smart=sec.get("fut_smart"),
        fut_signal=sec.get("fut_signal") or "neutral", fut_crowding=crowding, fut_aligned=aligned, fut_note=sec.get("fut_note") or "",
    )
    pts = (50.0 + 50.0 * inst / maxabs) if maxabs else 50.0
    if aligned:
        pts = _clamp(pts + 10.0)
    elif crowding:
        pts = _clamp(pts - 10.0)
    return round(pts, 1), d


def _thesis(c, sig, st, turnover, rvol, flow, tier):
    """Three plain-English bullets: why this may be worth a look."""
    mb, ms = sig.get("ma_buy") or 0, sig.get("ma_sell") or 0
    rsi, mom = sig.get("rsi"), st["mom20"]
    r = ("not available" if rsi is None else f"{rsi:.0f} (low, with room to recover)" if rsi < 45 else f"{rsi:.0f} (healthy zone)" if rsi <= 65
         else f"{rsi:.0f} (strong, getting warm)" if rsi <= 75 else f"{rsi:.0f} (overbought, so be careful)")
    one = (f"Trend: {mb} of {mb + ms} moving averages say buy; RSI {r}" if mb + ms else f"Trend: RSI {r}")
    one += f"; the price is {mom:+.1f}% over 20 days." if mom is not None else "."
    rv = f", {rvol:.1f}x its 20-day average volume" if rvol else ""
    two = (f"Liquidity: {money(turnover)} changed hands today{rv}, so " +
           ("you can usually get in and out easily." if tier != "high" and turnover >= risk.TURNOVER_MID_MIN else "it can be hard to sell quickly at a fair price; keep it small."))
    if flow["available"]:
        w = "bought" if flow["inst"] > 0 else "sold"
        where = "stocks outside the main NCCPL sectors" if flow["code"] == nccpl.OTHER_SECTOR else f"the {flow['sector']} sector"
        three = (f"Smart money: institutions net {w} {money(abs(flow['inst']))} in {where} over {flow['days']} day{'s' if flow['days'] != 1 else ''}, "
                 f"while retail investors net {'bought' if flow['retail'] > 0 else 'sold'} {money(abs(flow['retail']))}.")
        if flow.get("fut_note"):
            three += " " + flow["fut_note"] + "."
    else:
        three = "Smart money: no NCCPL sector data saved yet, so this part of the score stays neutral."
    return [one, two, three]


def _build(c, sig, st, flows, maxabs, low, high):
    price, volume = pkr(c["price_p"]), c["volume"] or 0
    turnover = price * volume
    rvol = volume / st["avg_vol"] if st["avg_vol"] else None
    tier, tier_label, tier_why = risk.screen_tier(turnover, st["vol20"], low, high)
    raw = scanner.score(sig.get("ma_buy"), sig.get("ma_sell"), sig.get("rsi"), sig.get("macd"), st["mom20"], None, c["change_pct"])
    tech, liq = round(_clamp(raw / TECH_MAX * 100), 1), _liquidity_points(turnover, rvol)
    flow_pts, flow = _flow_for(c, flows, maxabs)
    parts = {"technicals": tech, "liquidity": liq, "flow": flow_pts,
             "technicals_pts": round(tech * WEIGHTS["technicals"] / 100, 1), "liquidity_pts": round(liq * WEIGHTS["liquidity"] / 100, 1),
             "flow_pts": round(flow_pts * WEIGHTS["flow"] / 100, 1), "weights": WEIGHTS}
    score = round(parts["technicals_pts"] + parts["liquidity_pts"] + parts["flow_pts"], 1)
    stop_pct, basis = stop_distance(st)
    return {"symbol": c["symbol"], "name": c["name"], "sector": flow["sector"], "price": price, "change_pct": c["change_pct"], "volume": volume,
            "turnover": round(turnover), "turnover_label": money(turnover), "rvol": None if rvol is None else round(rvol, 2),
            "score": score, "score_parts": parts, "verdict": sig.get("verdict"), "signal_source": sig.get("source"),
            "risk": tier, "risk_label": tier_label, "risk_why": tier_why, "reason": _trigger(st["closes"], rvol, sig, c["change_pct"], flow_pts), "smart_money": flow,
            "thesis": _thesis(c, sig, st, turnover, rvol, flow, tier),
            "stop": {"pct": stop_pct, "price": round(price * (1 - stop_pct / 100), 2), "basis": basis}}


# ---------------- the market pulse ----------------
def _tip(trend, flows, best):
    top = flows.get("top_inflow")
    if trend["label"] == "Downtrend":
        return "Weak market: trade smaller than usual, favour Low Risk names, and wait for volume to confirm before buying."
    if top and trend["label"] == "Uptrend":
        short = nccpl.PSX_SHORT.get(top["code"], top["sector"])
        return f"Firm market and institutions are buying {short}: look for set-ups there with above-average volume, and set the stop shown before you buy."
    if trend["label"] == "Uptrend":
        return "Firm market: stay with stocks that trade PKR 50M or more a day, and keep each position to a small share of your money."
    if best:
        return "Choppy market: prefer stocks that just moved above their 20-day average on higher volume, and skip the rest."
    return "Few stocks pass the liquidity floor right now: waiting is also a position."


def _trend_label(members):
    """(share of members above their 20-day average in %, label)."""
    n = len(members)
    pct = round(sum(1 for m in members if m) / n * 100) if n else None
    return pct, ("Unknown" if pct is None else "Uptrend" if pct >= 60 else "Downtrend" if pct <= 40 else "Sideways")


def trend_now():
    """The KSE-100 trend alone (reads only the index members' history, so it is much quicker than the full lists). Kept for 5 minutes."""
    hit = _cache.get("trend")
    if hit and time.time() - hit[0] < _CACHE_SECONDS:
        return hit[1]
    rows = db.rows("SELECT symbol, price_p, in_kse100 FROM companies WHERE price_p>0")
    pool = [c for c in rows if c["in_kse100"]] or rows
    members = []
    for c in pool:
        sma = _stats(c["symbol"])["sma20"]
        if sma:
            members.append(pkr(c["price_p"]) > sma)
    pct, label = _trend_label(members)
    out = {"label": label, "above_pct": pct, "members": len(members)}
    _cache["trend"] = (time.time(), out)
    return out


def _pulse(members, flows, best):
    n = len(members)
    pct, label = _trend_label(members)
    idx = next((i for i in universe.macro_strip() if i["label"] == "KSE-100"), {}) or {}
    trend = {"label": label, "above_pct": pct, "members": n, "index": idx.get("last"), "index_change_pct": idx.get("change_pct"),
             "text": "No price history yet" if pct is None else f"{pct}% of {n} KSE-100 stocks are above their 20-day average"}
    top = flows.get("top_inflow")
    flow = {"available": bool(flows["available"]), "days": flows["days_used"], "days_wanted": flows["days_wanted"],
            "sector": None if not top else nccpl.PSX_SHORT.get(top["code"], top["sector"]), "net": None if not top else top["inst"],
            "label": None if not top else money(top["inst"], True), "dates": flows["dates"]}
    return {"trend": trend, "flow": flow, "tip": _tip(trend, flows, best)}


# ---------------- the lists ----------------
def _ranked(shariah_only):
    """Score every stock with a stored signal. Reading each stock's history makes this the slow part, so the result is kept for 5 minutes."""
    hit = _cache.get(shariah_only)
    if hit and time.time() - hit[0] < _CACHE_SECONDS:
        return hit[1]
    flows = nccpl.sector_flows()
    maxabs = max((abs(s["inst"]) for s in flows["sectors"].values()), default=0)
    low, high = db.get_setting("low_vol"), db.get_setting("high_vol")
    rows = db.rows("SELECT * FROM companies WHERE price_p>0")
    kse = {c["symbol"] for c in rows if c["in_kse100"]} or {c["symbol"] for c in rows}
    members, best, spec, every = [], [], [], {}
    for c in rows:
        st = _stats(c["symbol"])
        if c["symbol"] in kse and st["sma20"]:
            members.append(pkr(c["price_p"]) > st["sma20"])
        if shariah_only and c["shariah"] != "Islamic":
            continue
        sig = signals.best(c["symbol"])
        every[c["symbol"]] = _build(c, sig or {}, st, flows, maxabs, low, high)          # the Opportunities table shows every stock, signal or not
        if not sig or not sig.get("reliable") or sig.get("verdict") in ("SELL", "STRONG SELL"):
            continue
        item = every[c["symbol"]]
        if item["turnover"] >= FLOOR:
            best.append(item)
        elif item["volume"] > 0:
            spec.append(item)
    for lst in (best, spec):
        lst.sort(key=lambda x: (-x["score"], x["symbol"]))
    out = {"setups": best[:LIMIT], "speculative": spec[:LIMIT], "pulse": _pulse(members, flows, best), "all": every}
    _cache[shariah_only] = (time.time(), out)
    return out


TABLE_KEYS = ("turnover", "turnover_label", "rvol", "score", "score_parts", "smart_money", "reason", "risk", "risk_label", "risk_why")


def table_rows():
    """{symbol: what the Opportunities table shows besides the price}: liquidity, smart money (NCCPL), setup reason, score and risk pill. Every stock with a
    price gets one (a stock without a stored signal just scores on liquidity and sector flow). Kept for 5 minutes with the lists."""
    items = _ranked(False)["all"]
    return {sym: dict({k: it[k] for k in TABLE_KEYS}, sector_label=it["sector"]) for sym, it in items.items()}


def _plain(kind, shariah_only):
    where = {"traded": "volume>0", "gainers": "change_pct>0", "losers": "change_pct<0"}[kind]
    order = {"traded": "volume DESC", "gainers": "change_pct DESC", "losers": "change_pct ASC"}[kind]
    low, high = db.get_setting("low_vol"), db.get_setting("high_vol")
    out = []
    for c in db.rows(f"SELECT * FROM companies WHERE price_p>0 AND {where} ORDER BY {order}, symbol"):
        if shariah_only and c["shariah"] != "Islamic":
            continue
        price, volume = pkr(c["price_p"]), c["volume"] or 0
        tier, label, why = risk.screen_tier(price * volume, _stats(c["symbol"])["vol20"], low, high)
        sig = signals.best(c["symbol"]) or {}
        out.append({"symbol": c["symbol"], "name": c["name"], "price": price, "change_pct": c["change_pct"], "volume": c["volume"], "score": None,
                    "verdict": sig.get("verdict"), "signal_source": sig.get("source"), "turnover": round(price * volume), "turnover_label": money(price * volume),
                    "risk": tier, "risk_label": label, "risk_why": why})
        if len(out) == LIMIT:
            break
    return out


def top(kind="setups", pid=None):
    """The top-10 list as the page shows it. `pid` marks the stocks that profile holds and applies its Islamic-only setting."""
    if kind not in KINDS:
        raise ValueError("Unknown list: choose " + ", ".join(KINDS))
    shariah_only, held = False, set()
    if pid:
        p = db.row("SELECT shariah_only FROM profiles WHERE id=?", (pid,))
        shariah_only = bool(p and p["shariah_only"])
        held = {h["symbol"] for h in db.rows("SELECT symbol FROM holdings WHERE profile_id=?", (pid,))}
    scored = kind in ("setups", "speculative")
    ranked = _ranked(shariah_only) if scored else None
    items = []
    for i, it in enumerate(ranked[kind] if scored else _plain(kind, shariah_only), 1):
        items.append(dict(it, rank=i, held=it["symbol"] in held, hz=horizon.align(horizon.slim(horizon.cached(it["symbol"])), it["verdict"] if "verdict" in it else horizon.verdict_of(it["symbol"]))))
    label, about = KINDS[kind]
    out = {"kind": kind, "label": label, "about": about, "items": items, "shariah_only": shariah_only,
           "kinds": [{"id": k, "label": v[0]} for k, v in KINDS.items()]}
    if scored:
        out.update(pulse=ranked["pulse"], weights=WEIGHTS, floor=FLOOR)
    return out
