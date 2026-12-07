"""Daily short-term score and its backtest ("Score Lab"). Read-only: nothing here places or changes an order.

The score (0-100) is for short-term, high-risk trading with a daily outcome. A stock can only be bought when its verdict
is STRONG BUY or BUY (NEUTRAL, SELL and STRONG SELL score nothing and are not eligible), and the points are:

  signal 25 / 15 (STRONG BUY / BUY)   moving-average agreement 15   indicator agreement 10   RSI 10
  MACD and trend strength 10   20-day momentum 10   volume confirmation 10   entry location (near support) 10

The test replays every stored day of a stock's history using only what was known at the close of that day, then plays the
trade forward with the agreed rules: buy the next day's open (the close if no open is stored), stop at 1x the stock's average
daily range (never under 2% or over 4%), target 1.5x the stop, stop moved to the entry price once the gain equals the stop
distance, exit on a SELL / STRONG SELL verdict, and always out at the close of the third day. PSX charges and an assumed
slippage are taken off every trade. History is split: the first 65% of the tested stretch is the "tuning" part and the last 35% is the "test"
part that the first part never saw. A stock needs 120 finished days stored; the days before the tested stretch (40 at least, 200 when the
history is long) only warm the indicators up. A stock "fits" only if it passes the rules on both.

Honest limits (also shown on the page): the verdict used here is the one our own indicators compute from stored prices, because
Investing.com's past verdicts were never saved; days without a stored high/low are judged on the close; news and announcements
cannot be tested yet; results on ~3 years of one stock's history are evidence, not proof.
"""
import logging
import statistics
import threading
import time
from . import charges, config, db, indicators as ind, xmlstore
from .util import iso, now_pkt, safe_symbol

log = logging.getLogger("psx")

# ---- the score ----
WEIGHTS = {"verdict": 25, "ma": 15, "ind": 10, "rsi": 10, "trend": 10, "momentum": 10, "volume": 10, "location": 10}
VERDICT_POINTS = {"STRONG BUY": 25.0, "BUY": 15.0}
SELL_VERDICTS = ("SELL", "STRONG SELL")
NO_CHASE_PCT = 5.0                 # not eligible when the stock is already up this much on the signal day
GAP_SKIP_PCT = 2.0                 # skip the trade when the next open is this far above the signal day's close
MIN_VOLUME = {"HIGH": 200_000, "MEDIUM": 50_000, "SAFE": 50_000}
DEFAULT_MIN_SCORE = 60.0
BUCKETS = [(40, 50), (50, 60), (60, 70), (70, 80), (80, 101)]
BUCKET_MIN = 40.0

# ---- the trade ----
STOP_MIN, STOP_MAX, TARGET_MULT, MAX_HOLD_DAYS = 2.0, 4.0, 1.5, 3
SLIPPAGE = {"HIGH": 0.30, "MEDIUM": 0.15, "SAFE": 0.05}       # assumed, whole round trip, percent
LOCK_PCT = 7.2                                                 # a close this far below the previous close is a locked lower circuit

# ---- the test ----
WARM, WINDOW = 200, 260            # with a long history the first 200 bars only feed the 200-day average; each day looks at the 260 bars up to it
MIN_WARM = 40                      # a short history warms up on this many days (RSI, MACD, ADX and the 20/30-day averages are meaningful from about 35)
EVAL_DAYS = 120                    # the tested stretch when the history allows it (a stock with 205 stored days: 85 warm-up + 120 tested)
TEST_FRAC = 0.35                   # the newest 35% of the tested stretch is kept unseen, the first 65% is tuned on
MIN_BARS_TOTAL = 120               # fewest finished days a stock needs stored (it used to be 320)
BASELINE_STEP = 3
MIN_TRAIN, MIN_TEST = 15, 6        # trades needed in the tuning and the unseen part once a stock has a long history ...
SHORT_HISTORY_DAYS = 260           # ... a stock with 120 to 260 stored days cannot make that many signals, so it needs only
MIN_TRAIN_SHORT, MIN_TEST_SHORT = 5, 2
BUCKET_MIN_TRADES = 5              # a score band needs this many trades before it can be called a stock's best band (2-3 trade flukes must not win)
RULES = "min%d-warm%d_%d-test%d-trades%d_%d-zones%d-v4" % (MIN_BARS_TOTAL, MIN_WARM, WARM, round(TEST_FRAC * 100), MIN_TRAIN_SHORT, MIN_TEST_SHORT, BUCKET_MIN_TRADES)     # stamped on every saved report; a different stamp means old rules
FIT = {"win_rate": 55.0, "avg_net": 0.5, "profit_factor": 1.3, "top_share": 30.0}
MAX_STOCKS = 600

ASSUMPTIONS = [
    "Verdicts are computed by our own indicators from stored prices (Investing.com's past verdicts were never saved), so live Auto-buy, which reads Investing.com, can differ.",
    "A signal is read at the close of a day. The buy is the next day's open, or that day's close when no open is stored. A buy is skipped if the open is more than %g%% above the signal close." % GAP_SKIP_PCT,
    "Stop = the stock's 14-day average daily range, never under %g%% or over %g%%. Target = %g times the stop. Once the gain equals the stop distance, the stop moves to the entry price." % (STOP_MIN, STOP_MAX, TARGET_MULT),
    "Always out at the close of day %d (the buy day is day 1), or earlier on a SELL / STRONG SELL verdict." % MAX_HOLD_DAYS,
    "If one day's high and low would have touched both the stop and the target, the stop counts. A gap through the stop exits at the open.",
    "A stop or signal exit on a day that closes locked at the lower circuit cannot be sold that day, so it exits at the next day's close.",
    "Days without a stored high and low are judged on the close only, which hides moves inside the day.",
    "Costs: PSX charges both ways plus assumed slippage (High %.2f%%, Medium %.2f%%, Safe %.2f%% for the round trip)." % (SLIPPAGE["HIGH"], SLIPPAGE["MEDIUM"], SLIPPAGE["SAFE"]),
    "Stocks need an average volume of at least %s (High) or %s (others) shares a day to be eligible." % (f"{MIN_VOLUME['HIGH']:,}", f"{MIN_VOLUME['MEDIUM']:,}"),
    "No news or announcement rule is tested: that history was never saved. Results from these are only a start.",
]

_state = {"running": False, "done": 0, "total": 0, "message": ""}
_lock = threading.Lock()


# ---------------- features ----------------
def _pivots(b):
    h, l, c = b.get("h"), b.get("l"), b["c"]
    if h and l and h >= l > 0:
        p = (h + l + c) / 3.0
        return {"s1": 2 * p - h, "p": p, "r1": 2 * p - l}
    return None


def warm_for(n):
    """How many of a stock's n stored days only warm the indicators up. A long history keeps the full 200 days (for the 200-day average) and still
    has 120 days to test on; a shorter one warms up on fewer days, never fewer than MIN_WARM, so that the tested stretch stays as long as it can."""
    return max(MIN_WARM, min(WARM, n - EVAL_DAYS))


def feature_at(bars, i, warm=MIN_WARM):
    """Everything the score needs about day i, from bars up to and including i only. None while there is too little history."""
    if i < warm or i >= len(bars):
        return None
    sig = ind.compute_signal(bars[max(0, i - WINDOW + 1): i + 1])
    if not sig.get("reliable"):
        return None
    c, prev = bars[i]["c"], bars[i - 1]["c"]
    mom = (c / bars[i - 20]["c"] - 1) * 100 if bars[i - 20]["c"] else None
    vv = [b.get("v") or 0 for b in bars[max(0, i - 19): i + 1]]
    vv = [v for v in vv if v > 0]
    atr_pct, atr_guess = sig.get("atr_pct"), False
    if not atr_pct:
        rets = [(bars[k]["c"] / bars[k - 1]["c"] - 1) * 100 for k in range(i - 13, i + 1) if bars[k - 1]["c"]]
        atr_pct, atr_guess = (statistics.pstdev(rets) if len(rets) > 3 else 3.0), True
    return {"verdict": sig["verdict"], "ma_buy": sig["ma_buy"], "ma_sell": sig["ma_sell"], "ind_buy": sig["ind_buy"], "ind_sell": sig["ind_sell"],
            "rsi": sig["rsi"], "macd": sig["macd"], "adx": sig["adx"], "plus_di": sig["plus_di"], "minus_di": sig["minus_di"],
            "vol_ratio": sig["vol_ratio"], "atr_pct": float(atr_pct), "atr_guess": atr_guess, "mom20": mom,
            "chg_pct": (c / prev - 1) * 100 if prev else 0.0, "avg_vol": sum(vv) / len(vv) if len(vv) >= 5 else None,
            "close": c, "pivots": _pivots(bars[i]), "has_hl": "h" in bars[i] and "l" in bars[i]}


def features(bars, warm=MIN_WARM):
    return [feature_at(bars, i, warm) for i in range(len(bars))]


# ---------------- the score ----------------
def _rsi_points(r):
    if r is None:
        return 5.0
    if 45 <= r <= 65:
        return 10.0
    if r < 45:
        return 10.0 * max(0.0, (r - 25) / 20)
    return 10.0 * max(0.0, (75 - r) / 10) if r <= 75 else 0.0


def score_parts(f):
    """{part: points} for one day's features. The verdict part is 0 for a verdict that cannot be bought."""
    mt = f["ma_buy"] + f["ma_sell"]
    it = f["ind_buy"] + f["ind_sell"]
    trend = 5.0 if (f["macd"] is not None and f["macd"] > 0) else 0.0
    if f["adx"] is None or f["plus_di"] is None or f["minus_di"] is None:
        trend += 2.5                                               # no high/low history: ADX unknown, count it as half
    elif f["plus_di"] > f["minus_di"]:
        trend += 5.0 * min(f["adx"], 30.0) / 30.0
    vr = f["vol_ratio"]
    volume = 5.0 if vr is None else 10.0 * min(max(vr - 0.5, 0.0), 1.0)
    pv = f["pivots"]
    if pv and pv["r1"] > pv["s1"]:
        location = 10.0 * (1.0 - min(max((f["close"] - pv["s1"]) / (pv["r1"] - pv["s1"]), 0.0), 1.0))
    else:
        location = 5.0
    mom = f["mom20"]
    return {"verdict": VERDICT_POINTS.get(f["verdict"], 0.0),
            "ma": 15.0 * f["ma_buy"] / mt if mt else 7.5,
            "ind": 10.0 * f["ind_buy"] / it if it else 5.0,
            "rsi": _rsi_points(f["rsi"]), "trend": trend,
            "momentum": 0.0 if (mom is None or mom <= 0) else 10.0 * min(mom, 15.0) / 15.0,
            "volume": volume, "location": location}


def evaluate(f, tier):
    """{score, parts, eligible, why_not} for one day. Eligible = a buyable verdict, not chasing, and enough volume."""
    if not f:
        return {"score": None, "parts": {}, "eligible": False, "why_not": ["not enough history"]}
    parts = score_parts(f)
    why = []
    if f["verdict"] not in VERDICT_POINTS:
        why.append(f"verdict {f['verdict']} cannot be bought")
    if f["chg_pct"] >= NO_CHASE_PCT:
        why.append(f"already up {f['chg_pct']:.1f}% today")
    need = MIN_VOLUME.get(tier, 50_000)
    if f["avg_vol"] is None or f["avg_vol"] < need:
        why.append(f"average volume under {need:,} shares")
    return {"score": round(sum(parts.values()), 1), "parts": {k: round(v, 1) for k, v in parts.items()}, "eligible": not why, "why_not": why}


# ---------------- one trade ----------------
def cost_pct(tier):
    return 2 * charges.all_in_rate() * 100.0 + SLIPPAGE.get(tier, 0.30)


def simulate(bars, F, i, tier, score=None):
    """Play the trade signalled at the close of day i. Returns a dict, or None when it could not have been made."""
    n, e = len(bars), i + 1
    if e >= n or not F[i]:
        return None
    be = bars[e]
    has_open = be.get("o") is not None
    entry = be["o"] if has_open else be["c"]
    if has_open and entry > bars[i]["c"] * (1 + GAP_SKIP_PCT / 100.0):
        return None
    s = min(max(F[i]["atr_pct"], STOP_MIN), STOP_MAX)
    cur_stop, target = entry * (1 - s / 100.0), entry * (1 + TARGET_MULT * s / 100.0)
    guessed = (not has_open) or F[i]["atr_guess"]
    last = min(e + MAX_HOLD_DAYS - 1, n - 1)
    exit_px = reason = None
    j = e
    while j <= last:
        b = bars[j]
        hl = "h" in b and "l" in b
        if not (j == e and not has_open):                              # bought at the close: nothing can happen that same day
            if j > e and b.get("o") is not None and b["o"] <= cur_stop:
                exit_px, reason = b["o"], "stop"
            elif j > e and b.get("o") is not None and b["o"] >= target:
                exit_px, reason = b["o"], "target"
            elif hl:
                if b["l"] <= cur_stop:
                    exit_px, reason = cur_stop, ("stop" if cur_stop < entry else "break-even")
                elif b["h"] >= target:
                    exit_px, reason = target, "target"
            else:
                guessed = True
                if b["c"] <= cur_stop:
                    exit_px, reason = b["c"], ("stop" if cur_stop < entry else "break-even")
                elif b["c"] >= target:
                    exit_px, reason = b["c"], "target"
        if reason:
            break
        if (b["h"] if hl else b["c"]) >= entry * (1 + s / 100.0):
            cur_stop = max(cur_stop, entry)
        if F[j] and F[j]["verdict"] in SELL_VERDICTS:
            exit_px, reason = b["c"], "signal"
            break
        if j == last:
            exit_px, reason = b["c"], "time"
            break
        j += 1
    locked = False
    if reason in ("stop", "break-even", "signal") and j > 0 and bars[j]["c"] <= bars[j - 1]["c"] * (1 - LOCK_PCT / 100.0):
        locked = True                                                  # closed locked down: it could not be sold today
        if j + 1 < n:
            j, exit_px = j + 1, bars[j + 1]["c"]
    gross = (exit_px / entry - 1) * 100.0
    return {"i": i, "signal_date": bars[i]["d"], "entry_date": be["d"], "exit_date": bars[j]["d"], "entry": round(entry, 4), "exit": round(exit_px, 4),
            "gross_pct": round(gross, 3), "net_pct": round(gross - cost_pct(tier), 3), "reason": reason + (" (locked)" if locked else ""),
            "days": j - e + 1, "stop_pct": round(s, 2), "score": score, "guessed": guessed, "locked": locked, "exit_i": j}


# ---------------- numbers about a set of trades ----------------
def metrics(trades):
    nets = [t["net_pct"] for t in trades]
    n = len(nets)
    if not n:
        return {"n": 0, "win_rate": None, "avg_net": None, "profit_factor": None, "top_share": None, "avg_days": None, "exits": {}}
    gains = sum(x for x in nets if x > 0)
    losses = -sum(x for x in nets if x < 0)
    total = sum(nets)
    exits = {}
    for t in trades:
        key = t["reason"].split(" ")[0]
        exits[key] = exits.get(key, 0) + 1
    return {"n": n, "win_rate": round(100.0 * sum(1 for x in nets if x > 0) / n, 1), "avg_net": round(total / n, 3),
            "profit_factor": round(min(gains / losses, 99.0), 2) if losses > 0 else (99.0 if gains > 0 else None),
            "top_share": round(100.0 * max(nets) / total, 1) if total > 0 else None,
            "avg_days": round(sum(t["days"] for t in trades) / n, 2), "exits": exits}


def passes(m):
    """(ok, [what failed]) for the fit rules. Needs trades in m."""
    bad = []
    if m["n"] == 0:
        return False, ["no trades"]
    if (m["win_rate"] or 0) < FIT["win_rate"]:
        bad.append(f"win rate {m['win_rate']}% under {FIT['win_rate']:g}%")
    if (m["avg_net"] if m["avg_net"] is not None else -99) < FIT["avg_net"]:
        bad.append(f"average net {m['avg_net']}% under {FIT['avg_net']:g}%")
    if (m["profit_factor"] or 0) < FIT["profit_factor"]:
        bad.append(f"profit factor {m['profit_factor']} under {FIT['profit_factor']:g}")
    if m["top_share"] is None or m["top_share"] > FIT["top_share"]:
        bad.append("one trade makes most of the profit" if m["top_share"] else "no net profit")
    return not bad, bad


def min_trades(n_days):
    """(tuning, test) trades a stock needs before it can be called Fit or No fit: 5 and 2 with 120 to 260 stored days, 15 and 6 with more."""
    return (MIN_TRAIN_SHORT, MIN_TEST_SHORT) if n_days <= SHORT_HISTORY_DAYS else (MIN_TRAIN, MIN_TEST)


def status_for(train, test, n_days=None):
    need_tr, need_te = min_trades(n_days) if n_days else (MIN_TRAIN, MIN_TEST)
    if train["n"] < need_tr or test["n"] < need_te:
        return "not enough evidence", f"{train['n']} trades in the tuning part (need {need_tr}), {test['n']} in the test part (need {need_te})"
    ok_tr, bad_tr = passes(train)
    ok_te, bad_te = passes(test)
    if ok_tr and ok_te:
        return "fits", "passes on both the tuning part and the unseen test part"
    return "no fit", ("tuning part: " + "; ".join(bad_tr) if bad_tr else "") + (" | " if bad_tr and bad_te else "") + ("test part: " + "; ".join(bad_te) if bad_te else "")


# ---------------- one stock ----------------
def _usable(symbol):
    bars, _ = xmlstore.load_history(symbol)
    return [b for b in bars if not b["provisional"]], bars


VERDICTS = ("STRONG BUY", "BUY", "NEUTRAL", "SELL", "STRONG SELL")


def own_verdict(bars):
    """The app's own verdict from the stored daily bars (the one the score uses). None when there is too little history to trust it."""
    if len(bars) < ind.MIN_BARS:
        return None
    sig = ind.compute_signal(bars[-WINDOW:])
    return sig["verdict"] if sig.get("reliable") else None


def investing_verdicts(symbols):
    """Latest stored Investing.com verdict per stock: {symbol: {verdict, ts}}. In demo mode the demo signal stands in for it."""
    src = "demo" if config.demo_mode() else "investing"
    out = {}
    for r in db.rows("SELECT symbol,verdict,ts FROM signals WHERE source=?", (src,)):
        if r["symbol"] in symbols and r["verdict"] in VERDICTS:
            out[r["symbol"]] = {"verdict": r["verdict"], "ts": r["ts"]}
    return out


def analyse(symbol, tier, min_score=DEFAULT_MIN_SCORE, with_trades=False):
    """Replay one stock. Returns its row plus the raw lists the report adds up."""
    bars, all_bars = _usable(symbol)
    row = {"symbol": symbol, "tier": tier, "bars": len(bars), "own": own_verdict(all_bars)}
    out = {"row": row, "independent": [], "baseline": []}
    if len(bars) < MIN_BARS_TOTAL:
        row.update(status="not enough history", reason=f"{len(bars)} finished days stored (need {MIN_BARS_TOTAL})", train=metrics([]), test=metrics([]), today=None)
        return out
    n = len(bars)
    warm = warm_for(n)
    row["warm"], row["tested_days"] = warm, n - warm
    F = features(bars, warm)
    split = warm + int(round((n - warm) * (1 - TEST_FRAC)))
    evals = [evaluate(f, tier) if f else None for f in F]
    trades, free = [], 0
    for i in range(warm, n - 1):
        ev = evals[i]
        if ev and ev["eligible"] and ev["score"] >= BUCKET_MIN:
            t = simulate(bars, F, i, tier, ev["score"])
            if t:
                out["independent"].append((ev["score"], t["net_pct"], i >= split))
                if ev["score"] >= min_score and i >= free:
                    t["test"] = i >= split
                    trades.append(t)
                    free = t["exit_i"]
        if (i - warm) % BASELINE_STEP == 0:
            b = simulate(bars, F, i, tier)
            if b:
                out["baseline"].append((b["net_pct"], i >= split))
    train, test = [t for t in trades if not t["test"]], [t for t in trades if t["test"]]
    mt, me = metrics(train), metrics(test)
    need_tr, need_te = min_trades(n)
    st, why = status_for(mt, me, n)
    now_f = feature_at(all_bars, len(all_bars) - 1, warm) if len(all_bars) > warm else None
    today = evaluate(now_f, tier) if now_f else None
    if today:
        today.update(verdict=now_f["verdict"], rsi=now_f["rsi"], ma_buy=now_f["ma_buy"], ma_sell=now_f["ma_sell"], date=all_bars[-1]["d"],
                     intraday=bool(all_bars[-1]["provisional"]))
    row.update(status=st, reason=why, train=mt, test=me, guessed=sum(1 for t in trades if t["guessed"]), locked=sum(1 for t in trades if t["locked"]),
               train_ok=passes(mt)[0] if mt["n"] >= need_tr else None, test_ok=passes(me)[0] if me["n"] >= need_te else None, today=today,
               need_train=need_tr, need_test=need_te, thin=need_tr < MIN_TRAIN, zone=zone_of(_bucket_stats(out["independent"]), today))
    if with_trades:
        out["trades"] = trades
    return out


# ---------------- the report ----------------
def _stats(vals):
    n = len(vals)
    if not n:
        return {"n": 0, "win_rate": None, "avg_net": None, "profit_factor": None}
    g, l = sum(v for v in vals if v > 0), -sum(v for v in vals if v < 0)
    return {"n": n, "win_rate": round(100.0 * sum(1 for v in vals if v > 0) / n, 1), "avg_net": round(sum(vals) / n, 3),
            "profit_factor": round(min(g / l, 99.0), 2) if l > 0 else (99.0 if g > 0 else None)}


def _bucket_stats(rows):
    """rows: (score, net_pct, in_test_part). One line per score band."""
    out = []
    for lo, hi in BUCKETS:
        sel = [r for r in rows if lo <= r[0] < hi]
        out.append({"from": lo, "to": min(hi, 100), "all": _stats([r[1] for r in sel]), "test": _stats([r[1] for r in sel if r[2]])})
    return out


def _band(b):
    lab = "%d-%d" % (b["from"], b["to"])
    return {"label": lab, "from": b["from"], "to": b["to"], **{k: b["all"][k] for k in ("n", "win_rate", "avg_net", "profit_factor")}}


def zone_of(buckets, today=None):
    """One stock's score zones, from its own bucket stats (_bucket_stats of that stock's signals only).
    best = the band with the highest profit factor among bands with at least BUCKET_MIN_TRADES (5) trades and a positive average net return
    (None when no band was profitable). extended = today's score is over 80 while the stock's 80-100 band lost money on average: buying it now is
    chasing a peak that, for this stock, did not pay. `pill` is the warning text the pages show."""
    bands = [_band(b) for b in buckets]
    good = [b for b in bands if b["n"] >= BUCKET_MIN_TRADES and b["profit_factor"] is not None and (b["avg_net"] or 0) > 0]
    best = max(good, key=lambda b: (b["profit_factor"], b["avg_net"])) if good else None
    high = bands[-1] if bands else None
    score = (today or {}).get("score")
    ext = bool(score is not None and score > 80 and high and high["n"] >= 1 and high["avg_net"] is not None and high["avg_net"] < 0)
    pill = None
    if ext:
        pill = "Extended (>80) \u2014 Best Edge: %s" % best["label"] if best else "Extended (>80) \u2014 no profitable score zone yet"
    return {"best": best, "high": high, "bands": bands, "score": score, "extended": ext, "pill": pill}


_zone_cache = {"at": 0.0, "gen": None, "data": {}}
_zone_one = {}                         # symbol -> (time, row, min_score)


def zones():
    """{symbol: zone} for every stock in the saved Score Lab report (read at most once a minute). Empty until a run has finished."""
    if time.time() - _zone_cache["at"] < 60:
        return _zone_cache["data"]
    rep = get_report()
    data = {r["symbol"]: r["zone"] for r in (rep or {}).get("rows", []) if r.get("zone")}
    _zone_cache.update(at=time.time(), data=data)
    return data


def _report_min_score():
    rep = db.get_kv("dayscore_report", None) or {}
    try:
        return float((rep.get("params") or {}).get("min_score") or DEFAULT_MIN_SCORE)
    except (TypeError, ValueError):
        return DEFAULT_MIN_SCORE


def lab_row(symbol, ttl=900):
    """The Score Lab row of one stock worked out now from its stored history (status, tuning / test results, today's score and its score zones),
    kept for 15 minutes. Uses the minimum score of the last Score Lab run, so Auto-buy and the Score Lab page agree on what a Fit is."""
    symbol = safe_symbol(symbol)
    ms = _report_min_score()
    hit = _zone_one.get(symbol)
    if hit and hit[2] == ms and time.time() - hit[0] < ttl:
        return hit[1]
    c = db.row("SELECT tier FROM companies WHERE symbol=?", (symbol,))
    row = analyse(symbol, (c or {}).get("tier") or "HIGH", ms)["row"]
    _zone_one[symbol] = (time.time(), row, ms)
    return row


def zone_for(symbol, ttl=900):
    """The score zones of one stock (Stock Detail). None when it has under 120 stored days."""
    return lab_row(symbol, ttl).get("zone")


def gate(row):
    """(ok, why) for the Auto-buy switch "only buy stocks that pass Score Lab": a Fit, or a positive edge on the unseen test part (at least the
    minimum number of test trades and an average net return above 0). `why` is the sentence for the scan table."""
    st = row.get("status")
    if st == "not enough history":
        return False, "Score Lab needs %d stored days (%s)" % (MIN_BARS_TOTAL, row.get("reason") or "too few")
    if st == "fits":
        return True, "Score Lab Fit"
    te = row.get("test") or {}
    if te.get("n", 0) >= (row.get("need_test") or MIN_TEST_SHORT) and (te.get("avg_net") or 0) > 0:
        return True, "positive test-part edge (%+.2f%% over %d trades)" % (te["avg_net"], te["n"])
    if st == "not enough evidence":
        return False, "not enough Score Lab trades to judge it (%s)" % (row.get("reason") or "")
    return False, "not a Score Lab Fit and no positive test-part edge (%s)" % ((row.get("reason") or "")[:90])


def extended_reason(zone):
    """The scan-table sentence for a stock flagged Extended, or None."""
    if not zone or not zone.get("extended"):
        return None
    best = (zone.get("best") or {}).get("label")
    return "Skipped: Score %g Extended \u2014 %s" % (zone["score"], ("wait for %s pullback" % best) if best else "no profitable score zone yet, wait for a lower score")


def clear_zone_cache():
    _zone_cache.update(at=0.0, data={})
    _zone_one.clear()


def _persistence(rows):
    """Do stocks that fitted the tuning part also do well on the part they never saw?"""
    elig = [r for r in rows if r.get("train_ok") is not None and r.get("test_ok") is not None]
    a = [r for r in elig if r["train_ok"]]
    b = [r for r in elig if not r["train_ok"]]

    def pool(rs):
        n = sum(r["test"]["n"] for r in rs)
        return round(sum(r["test"]["avg_net"] * r["test"]["n"] for r in rs) / n, 3) if n else None
    return {"fitted_on_tuning": len(a), "of_them_pass_test": sum(1 for r in a if r["test_ok"]), "avg_net_test_of_them": pool(a),
            "not_fitted_on_tuning": len(b), "of_them_pass_test_anyway": sum(1 for r in b if r["test_ok"]), "avg_net_test_of_others": pool(b)}


def pick_symbols(tiers=("HIGH",), limit=MAX_STOCKS, symbols=None):
    if symbols:
        syms = [safe_symbol(s) for s in symbols]
        found = {r["symbol"]: r["tier"] for r in db.rows("SELECT symbol,tier FROM companies WHERE symbol IN (%s)" % ",".join("?" * len(syms)), syms)} if syms else {}
        return [(s, found.get(s) or "HIGH") for s in dict.fromkeys(syms)]
    marks = ",".join("?" * len(tiers))
    rs = db.rows("SELECT symbol,tier FROM companies WHERE tier IN (%s) AND price_p>0 ORDER BY COALESCE(volume,0) DESC, symbol LIMIT ?" % marks, (*tiers, limit))
    return [(r["symbol"], r["tier"]) for r in rs]


def check_params(p):
    p = dict(p or {})
    tiers = [t.upper() for t in (p.get("tiers") or ["HIGH"])]
    if not tiers or any(t not in ("HIGH", "MEDIUM", "SAFE") for t in tiers):
        raise ValueError("Tiers must be HIGH, MEDIUM or SAFE")
    try:
        min_score, limit = float(p.get("min_score", DEFAULT_MIN_SCORE)), int(p.get("limit", MAX_STOCKS))
    except (TypeError, ValueError):
        raise ValueError("Minimum score and the number of stocks must be numbers")
    if not 40 <= min_score <= 100:
        raise ValueError("Minimum score must be between 40 and 100")
    if not 1 <= limit <= MAX_STOCKS:
        raise ValueError(f"Number of stocks must be 1 to {MAX_STOCKS}")
    syms = p.get("symbols") or []
    if isinstance(syms, str):
        syms = [x for x in syms.replace(",", " ").split() if x]
    if len(syms) > 100:
        raise ValueError("At most 100 typed symbols")
    return {"tiers": tiers, "min_score": min_score, "limit": limit, "symbols": [safe_symbol(s) for s in syms]}


def run_report(params=None, progress=None):
    p = check_params(params)
    t0 = time.time()
    todo = pick_symbols(p["tiers"], p["limit"], p["symbols"])
    if not todo:
        raise ValueError("No stocks to test. Run discovery first, or type the symbols")
    names = {r["symbol"]: r["name"] for r in db.rows("SELECT symbol,name FROM companies")}
    rows, indep, base = [], [], []
    for k, (sym, tier) in enumerate(todo):
        if progress:
            progress(k, len(todo), sym)
        try:
            r = analyse(sym, tier, p["min_score"])
        except Exception as e:                                       # one odd history must not stop the run
            log.exception("score lab %s", sym)
            r = {"row": {"symbol": sym, "tier": tier, "bars": 0, "status": "error", "reason": type(e).__name__, "train": metrics([]), "test": metrics([]), "today": None, "own": None},
                 "independent": [], "baseline": []}
        r["row"]["name"] = names.get(sym)
        rows.append(r["row"])
        indep += r["independent"]
        base += r["baseline"]
    inv = investing_verdicts({r["symbol"] for r in rows})
    for r in rows:
        r["inv"] = inv.get(r["symbol"])
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    bl = [b[0] for b in base]
    bt = [b[0] for b in base if b[1]]
    rep = {"generated": iso(), "seconds": round(time.time() - t0, 1), "params": p, "assumptions": ASSUMPTIONS, "weights": WEIGHTS, "fit_rules": FIT,
           "rules": RULES, "split": {"test_fraction": TEST_FRAC, "min_train": MIN_TRAIN, "min_test": MIN_TEST, "min_train_short": MIN_TRAIN_SHORT, "min_test_short": MIN_TEST_SHORT,
                     "short_history_days": SHORT_HISTORY_DAYS},
           "counts": counts, "stocks": len(rows), "persistence": _persistence(rows), "buckets": _bucket_stats(indep),
           "baseline": {"all": _stats(bl), "test": _stats(bt)},
           "rows": sorted(rows, key=lambda r: ({"fits": 0, "no fit": 1, "not enough evidence": 2}.get(r["status"], 3),
                                                -(r["test"]["avg_net"] if r["test"]["avg_net"] is not None else -99)))}
    db.set_kv("dayscore_report", rep)
    clear_zone_cache()
    return rep


def _sg(x, d=2):
    return "%+.*f%%" % (d, x)


def chart_data(row, trades):
    """What the drill-down charts draw: the five score bands (win rate, average net, trades) and the cumulative simulated return after every trade,
    tuning part first, then the unseen test part. `trades` are the stock's non-overlapping trades in time order."""
    z = row.get("zone") or {}
    cum, k, out = 1.0, 0, []
    for t in trades:
        cum *= 1 + t["net_pct"] / 100.0
        k += 1
        out.append({"n": k, "date": t["exit_date"], "net": t["net_pct"], "cum": round((cum - 1) * 100.0, 2), "test": bool(t.get("test"))})

    def total(sel):
        c = 1.0
        for t in sel:
            c *= 1 + t["net_pct"] / 100.0
        return round((c - 1) * 100.0, 2) if sel else None
    return {"bands": z.get("bands") or [], "best": (z.get("best") or {}).get("label"), "extended": bool(z.get("extended")), "score": z.get("score"),
            "cum": out, "train_total": total([t for t in trades if not t.get("test")]), "test_total": total([t for t in trades if t.get("test")]),
            "split": sum(1 for t in trades if not t.get("test"))}


def verdict_summary(row):
    """Two plain-English sentences on why a stock is Fit or No fit, and where its edge is. Built only from numbers the test produced."""
    st, tr, te, z = row.get("status"), row.get("train") or {}, row.get("test") or {}, row.get("zone") or {}
    if st == "not enough history":
        return "Not enough history: only %d finished days are stored and the Score Lab needs %d before it can judge a stock. Run again after the next daily history update." % (
            row.get("bars") or 0, MIN_BARS_TOTAL)
    ntr, nte = tr.get("n", 0), te.get("n", 0)
    if st == "not enough evidence":
        first = "Not enough evidence: the tuning part made %d trades (it needs %d) and the test part %d (it needs %d), so any pattern here is a first look, not a verdict." % (
            ntr, row.get("need_train") or MIN_TRAIN, nte, row.get("need_test") or MIN_TEST)
    elif st == "fits":
        first = "Fit: it passed on both parts, averaging %s over %d tuning trades and %s over %d unseen test trades (test win rate %s%%)." % (
            _sg(tr["avg_net"]), ntr, _sg(te["avg_net"]), nte, "%g" % te["win_rate"])
    else:
        a, b = tr.get("avg_net"), te.get("avg_net")
        lead = ("the early tuning part lost %s on average over %d trades" % (_sg(a), ntr)) if (a is not None and a < 0) else \
               ("the tuning part averaged %s over %d trades" % (_sg(a), ntr)) if a is not None else "the tuning part had no trades"
        if b is None:
            tail = ""
        elif a is not None and b > a:
            tail = ", though the unseen test part improved to %s over %d trades" % (_sg(b), nte)
        else:
            tail = ", and the unseen test part gave %s over %d trades" % (_sg(b), nte)
        first = "No fit: %s%s, which does not clear the fit rules on both parts." % (lead, tail)
    best, high = z.get("best"), z.get("high") or {}
    loses_high = high.get("n", 0) >= 1 and (high.get("avg_net") or 0) < 0
    if best:
        second = "Best edge is in the %s score band (%s average over %d trades)" % (best["label"], _sg(best["avg_net"]), best["n"])
        second += "; avoid chasing above 80." if loses_high else "."
        if z.get("extended"):
            second = second[:-1] + ": today's score %g is Extended, so wait for a pullback." % z["score"]
    elif z.get("bands"):
        second = "No score band has paid yet with at least %d trades, so there is no sweet spot to aim for" % BUCKET_MIN_TRADES
        second += "; avoid chasing above 80." if loses_high else "."
    else:
        second = ""
    return (first + " " + second).strip()


def stock_detail(symbol, min_score=DEFAULT_MIN_SCORE):
    symbol = safe_symbol(symbol)
    c = db.row("SELECT symbol,name,tier FROM companies WHERE symbol=?", (symbol,))
    if not c:
        raise ValueError(f"{symbol} is not in the discovered universe")
    r = analyse(symbol, c["tier"] or "HIGH", float(min_score), with_trades=True)
    r["row"]["name"] = c["name"]
    r["row"]["inv"] = investing_verdicts({symbol}).get(symbol)
    trades = r.get("trades", [])
    return {"row": r["row"], "trades": [{k: v for k, v in t.items() if k not in ("i", "exit_i")} for t in trades[-40:]][::-1],
            "weights": WEIGHTS, "chart": chart_data(r["row"], trades), "summary": verdict_summary(r["row"])}


# ---------------- research queue ("+ Research" on Opportunities) ----------------
QUEUE_MAX = 40
_qlock = threading.Lock()
_rstate = {"running": False, "done": 0, "total": 0, "message": ""}


def research_queue():
    q = db.get_kv("research_queue", None)
    return [x for x in q if isinstance(x, str)] if isinstance(q, list) else []


def research_status():
    """The queue, the test result of every queued stock that has one, and whether a queue run is going."""
    q = research_queue()
    rows = db.get_kv("research_rows", None) or {}
    with _qlock:
        st = dict(_rstate)
    return {"symbols": q, "rows": [rows[x] for x in q if x in rows], "running": st["running"], "progress": st}


def research_set(symbol, on=True, run=True):
    """Add a stock to the queue (and test it in the background), or take it out. Returns the new status."""
    symbol = safe_symbol(symbol)
    with _qlock:
        q = research_queue()
        if on:
            if not db.row("SELECT 1 FROM companies WHERE symbol=?", (symbol,)):
                raise ValueError(f"{symbol} is not in the discovered universe")
            if symbol not in q:
                if len(q) >= QUEUE_MAX:
                    raise ValueError("The research queue holds at most %d stocks. Remove some first." % QUEUE_MAX)
                q.append(symbol)
        else:
            q = [x for x in q if x != symbol]
            rows = db.get_kv("research_rows", None) or {}
            if symbol in rows:
                rows.pop(symbol)
                db.set_kv("research_rows", rows)
        db.set_kv("research_queue", q)
    if on and run:
        research_start([symbol])
    return research_status()


def research_clear():
    with _qlock:
        db.set_kv("research_queue", [])
        db.set_kv("research_rows", {})
    return research_status()


def research_run(symbols=None, progress=None):
    """Test the queued stocks (or just `symbols`) one by one, with the minimum score of the last Score Lab run. The main Score Lab report is
    not touched: results are kept apart and shown above its table."""
    todo = [safe_symbol(x) for x in (symbols if symbols is not None else research_queue())]
    ms = _report_min_score()
    names = {r["symbol"]: r["name"] for r in db.rows("SELECT symbol,name FROM companies")}
    for k, sym in enumerate(todo):
        if progress:
            progress(k, len(todo), sym)
        tier = (db.row("SELECT tier FROM companies WHERE symbol=?", (sym,)) or {}).get("tier") or "HIGH"
        try:
            row = analyse(sym, tier, ms)["row"]
        except Exception as e:                                       # one odd history must not stop the queue
            log.exception("research %s", sym)
            row = {"symbol": sym, "tier": tier, "bars": 0, "status": "error", "reason": type(e).__name__, "train": metrics([]), "test": metrics([]), "today": None, "own": None}
        row["name"] = names.get(sym)
        try:
            row["inv"] = investing_verdicts({sym}).get(sym)
        except Exception:
            row["inv"] = None
        row["tested_at"] = iso()
        row["summary"] = verdict_summary(row)
        with _qlock:
            if sym in research_queue():                              # taken out while it was being tested: do not bring it back
                rows = db.get_kv("research_rows", None) or {}
                rows[sym] = row
                db.set_kv("research_rows", rows)
    return len(todo)


def research_start(symbols=None, wait=False):
    """Run the queue test in the background (one run at a time; stocks added during a run are picked up by the next call)."""
    with _qlock:
        if _rstate["running"]:
            _rstate["again"] = list(dict.fromkeys(_rstate.get("again", []) + [safe_symbol(x) for x in (symbols or research_queue())]))
            return {"started": False, "queued": True}
        _rstate.update(running=True, done=0, total=0, message="Starting...", again=[])

    def progress(k, n, s):
        with _qlock:
            _rstate.update(done=k, total=n, message=f"Testing {s} ({k + 1} of {n})")

    def work():
        try:
            research_run(symbols, progress)
            while True:
                with _qlock:
                    more = _rstate.get("again", [])
                    _rstate["again"] = []
                if not more:
                    break
                research_run(more, progress)
        except Exception:
            log.exception("research queue run")
        finally:
            with _qlock:
                _rstate.update(running=False, message="")
    if wait:
        work()
    else:
        threading.Thread(target=work, daemon=True, name="research-queue").start()
    return {"started": True}


def get_report():
    """The saved report, unless it was made under older rules (for example the 320-day minimum): those results are wrong now, so they are not shown."""
    rep = db.get_kv("dayscore_report", None)
    return rep if rep and rep.get("rules") == RULES else None


def stale_report():
    """A saved report made under older rules, or None."""
    rep = db.get_kv("dayscore_report", None)
    return rep if rep and rep.get("rules") != RULES else None


def refresh_stale():
    """Scheduler hook: when the saved report is from older rules, start one new run with the same settings (once per rules stamp, so a failing run
    is not retried every minute). Returns True when a run was started."""
    old = stale_report()
    if not old or db.get_kv("dayscore_rerun", None) == RULES:
        return False
    db.set_kv("dayscore_rerun", RULES)
    try:
        start(old.get("params") or None)
    except ValueError:                                           # a run is already going: that run saves a current report
        return False
    db.log_event(0, "system", "Score Lab results from older rules were cleared; re-running every stock with %d or more stored days" % MIN_BARS_TOTAL)
    return True


# ---------------- background run ----------------
def status(include_report=True):
    with _lock:
        st = dict(_state)
    err = db.get_kv("dayscore_error", None)
    report = get_report() if include_report else None
    nc = {}
    if report and report.get("rows"):
        try:
            from . import nccpl
            nc = {k: v for k, v in nccpl.signals_for([r["symbol"] for r in report["rows"]]).items() if v}
        except Exception:
            log.exception("nccpl signals for the Score Lab")          # extra information only: never break the Score Lab
    return {"running": st["running"], "progress": st, "report": report, "error": err, "nccpl": nc, "cleared_old": bool(stale_report())}


def start(params=None):
    p = check_params(params)
    with _lock:
        if _state["running"]:
            raise ValueError("A Score Lab run is already going")
        _state.update(running=True, done=0, total=0, message="Starting...")

    def progress(k, n, s):
        with _lock:
            _state.update(done=k, total=n, message=f"Testing {s} ({k + 1} of {n})")

    def work():
        try:
            run_report(p, progress)
        except Exception as e:
            log.exception("score lab run")
            db.set_kv("dayscore_error", {"at": iso(), "message": str(e)[:300]})
        finally:
            with _lock:
                _state.update(running=False, message="")
    threading.Thread(target=work, daemon=True, name="score-lab").start()
    return {"started": True}
