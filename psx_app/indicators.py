"""Deterministic technical indicators and Trend + Momentum strategy engine (pure Python, no external ML/TA deps).

Mirrors the Investing.com indicator layout (12 Moving Averages SMA/EMA 5..200 + up to 10 directional
oscillators + ATR) and adds Trend + Momentum confluence scoring for PSX daily OHLCV bars.
"""
import statistics

PERIODS = (5, 10, 20, 50, 100, 200)
MIN_BARS = 35  # enough for RSI(14), MACD(12,26), ADX(14), UO(28) to be meaningful


# ---------------- moving averages ----------------
def sma(v, n):
    return sum(v[-n:]) / n if len(v) >= n else None


def ema_list(v, n):
    if len(v) < n:
        return []
    k = 2.0 / (n + 1)
    e = sum(v[:n]) / n
    out = [e]
    for x in v[n:]:
        e = x * k + e * (1 - k)
        out.append(e)
    return out


def ema(v, n):
    l = ema_list(v, n)
    return l[-1] if l else None


# ---------------- close-only oscillators ----------------
def rsi_series(v, n=14):
    """Wilder RSI(n) series aligned to indices n .. len(v)-1."""
    if len(v) < n + 1:
        return []
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = v[i] - v[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    ag, al = gains / n, losses / n

    def _val(g, l):
        if l == 0:
            return 50.0 if g == 0 else 100.0
        return 100.0 - 100.0 / (1.0 + g / l)

    out = [_val(ag, al)]
    for i in range(n + 1, len(v)):
        d = v[i] - v[i - 1]
        ag = (ag * (n - 1) + max(d, 0.0)) / n
        al = (al * (n - 1) + max(-d, 0.0)) / n
        out.append(_val(ag, al))
    return out


def rsi(v, n=14):
    s = rsi_series(v, n)
    return s[-1] if s else None


def macd_full(v, fast=12, slow=26, signal=9):
    """Return (macd_line, signal_line, histogram) or (None, None, None)."""
    ef, es = ema_list(v, fast), ema_list(v, slow)
    if not ef or not es:
        return None, None, None
    # Align tail of fast EMA with slow EMA (slow starts slow-fast bars later)
    offset = slow - fast
    series = [ef[i + offset] - es[i] for i in range(len(es))]
    m = series[-1]
    sig_list = ema_list(series, signal)
    if not sig_list:
        return m, None, None
    s = sig_list[-1]
    return m, s, m - s


def macd(v, fast=12, slow=26):
    ef, es = ema_list(v, fast), ema_list(v, slow)
    if not ef or not es:
        return None
    return ef[-1] - es[-1]


def stoch_rsi(v, rsi_period=14, stoch_period=14):
    """STOCHRSI(14) scaled 0..100."""
    rs = rsi_series(v, rsi_period)
    if len(rs) < stoch_period:
        return None
    w = rs[-stoch_period:]
    lo, hi = min(w), max(w)
    if hi == lo:
        return 100.0 if w[-1] > 50 else 0.0 if w[-1] < 50 else 50.0
    return 100.0 * (w[-1] - lo) / (hi - lo)


def roc(v, n=12):
    """Rate of Change (%) over n bars."""
    if len(v) < n + 1 or not v[-1 - n]:
        return None
    return (v[-1] / v[-1 - n] - 1.0) * 100.0


# ---------------- OHLC indicators ----------------
def _true_ranges(highs, lows, closes):
    trs = []
    for i in range(1, len(closes)):
        h, l, pc = highs[i], lows[i], closes[i - 1]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return trs


def atr(highs, lows, closes, n=14):
    """Wilder Average True Range ATR(n)."""
    if len(closes) < n + 1:
        return None
    trs = _true_ranges(highs, lows, closes)
    if len(trs) < n:
        return None
    val = sum(trs[:n]) / n
    for tr in trs[n:]:
        val = (val * (n - 1) + tr) / n
    return val


def adx(highs, lows, closes, n=14):
    """Wilder ADX(n). Returns (adx, plus_di, minus_di) or (None, None, None)."""
    if len(closes) < 2 * n + 1:
        return None, None, None
    trs, pdms, mdms = [], [], []
    for i in range(1, len(closes)):
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdms.append(up if up > dn and up > 0 else 0.0)
        mdms.append(dn if dn > up and dn > 0 else 0.0)
        h, l, pc = highs[i], lows[i], closes[i - 1]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    tr_s = sum(trs[:n])
    pdm_s = sum(pdms[:n])
    mdm_s = sum(mdms[:n])
    dxs = []
    pdi = mdi = 0.0
    for i in range(n, len(trs)):
        if i > n:
            tr_s = tr_s - tr_s / n + trs[i]
            pdm_s = pdm_s - pdm_s / n + pdms[i]
            mdm_s = mdm_s - mdm_s / n + mdms[i]
        if tr_s <= 0:
            pdi = mdi = 0.0
            dxs.append(0.0)
        else:
            pdi = 100.0 * pdm_s / tr_s
            mdi = 100.0 * mdm_s / tr_s
            denom = pdi + mdi
            dxs.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
    if len(dxs) < n:
        return None, None, None
    adx_val = sum(dxs[:n]) / n
    for dx in dxs[n:]:
        adx_val = (adx_val * (n - 1) + dx) / n
    return adx_val, pdi, mdi


def stoch(highs, lows, closes, k_period=9, d_period=6):
    """Stochastic Oscillator STOCH(k_period, d_period). Returns (k, d) or (None, None)."""
    if len(closes) < k_period + d_period - 1:
        return None, None
    ks = []
    start = len(closes) - d_period
    for i in range(start, len(closes)):
        lo = min(lows[i - k_period + 1:i + 1])
        hi = max(highs[i - k_period + 1:i + 1])
        ks.append(50.0 if hi == lo else 100.0 * (closes[i] - lo) / (hi - lo))
    return ks[-1], sum(ks) / len(ks)


def williams_r(highs, lows, closes, n=14):
    """Williams %R(n), range -100..0."""
    if len(closes) < n:
        return None
    hi = max(highs[-n:])
    lo = min(lows[-n:])
    if hi == lo:
        return -50.0
    return -100.0 * (hi - closes[-1]) / (hi - lo)


def cci(highs, lows, closes, n=14):
    """Commodity Channel Index CCI(n)."""
    if len(closes) < n:
        return None
    tps = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(len(closes) - n, len(closes))]
    avg = sum(tps) / n
    md = sum(abs(t - avg) for t in tps) / n
    if md == 0:
        return 0.0
    return (tps[-1] - avg) / (0.015 * md)


def ultimate_oscillator(highs, lows, closes, s1=7, s2=14, s3=28):
    """Ultimate Oscillator(7, 14, 28), range 0..100."""
    if len(closes) < s3 + 1:
        return None
    bps, trs = [], []
    for i in range(len(closes) - s3, len(closes)):
        pc = closes[i - 1]
        tl = min(lows[i], pc)
        th = max(highs[i], pc)
        bps.append(closes[i] - tl)
        trs.append(th - tl)

    def _avg(k):
        tr_sum = sum(trs[-k:])
        return (sum(bps[-k:]) / tr_sum) if tr_sum > 0 else 0.5

    return 100.0 * (4.0 * _avg(s1) + 2.0 * _avg(s2) + _avg(s3)) / 7.0


def bull_bear_power(highs, lows, closes, n=13):
    """Elder's net Bull/Bear Power: (High - EMA(n)) + (Low - EMA(n))."""
    e = ema(closes, n)
    if e is None:
        return None
    return (highs[-1] - e) + (lows[-1] - e)


def volume_stats(volumes, n=20):
    """Return (avg_vol, vol_ratio) over the previous n sessions with positive volume."""
    if not volumes or len(volumes) < 5:
        return None, None
    prev = [v for v in volumes[-(n + 1):-1] if v and v > 0]
    if len(prev) < 5:
        prev = [v for v in volumes[-n:] if v and v > 0]
    if not prev:
        return None, None
    avg = sum(prev) / len(prev)
    cur = volumes[-1]
    ratio = (cur / avg) if (cur and cur > 0 and avg > 0) else None
    return avg, ratio


# ---------------- directional signal rules ----------------
def rsi_signal(r):
    if r is None:
        return None
    if r >= 70:
        return "Sell"      # overbought
    if r <= 30:
        return "Buy"       # oversold
    if r > 50:
        return "Buy"
    if r < 50:
        return "Sell"
    return "Neutral"


def macd_signal(m):
    if m is None:
        return None
    return "Buy" if m > 0 else "Sell" if m < 0 else "Neutral"


def _bounded_osc_signal(val, lo=20.0, hi=80.0, mid=50.0):
    if val is None:
        return None
    if val >= hi:
        return "Sell"
    if val <= lo:
        return "Buy"
    if val > mid:
        return "Buy"
    if val < mid:
        return "Sell"
    return "Neutral"


def adx_signal(adx_val, plus_di, minus_di):
    if adx_val is None or plus_di is None or minus_di is None:
        return None
    if adx_val < 20.0:
        return "Neutral"
    if plus_di > minus_di:
        return "Buy"
    if minus_di > plus_di:
        return "Sell"
    return "Neutral"


def williams_signal(w):
    if w is None:
        return None
    if w >= -20.0:
        return "Sell"
    if w <= -80.0:
        return "Buy"
    if w > -50.0:
        return "Buy"
    if w < -50.0:
        return "Sell"
    return "Neutral"


def cci_signal(c):
    if c is None:
        return None
    if c > 10.0:
        return "Buy"
    if c < -10.0:
        return "Sell"
    return "Neutral"


def zero_line_signal(val):
    if val is None:
        return None
    return "Buy" if val > 0 else "Sell" if val < 0 else "Neutral"


def ma_tally(closes):
    price = closes[-1]
    buy = sell = 0
    detail = {}
    for n in PERIODS:
        for kind, fn in (("sma", sma), ("ema", ema)):
            val = fn(closes, n)
            if val is None:
                continue
            sig = "Buy" if price > val else "Sell" if price < val else "Neutral"
            detail[f"{kind.upper()}{n}"] = (round(val, 4), sig)
            buy += sig == "Buy"
            sell += sig == "Sell"
    return buy, sell, detail


def verdict_from_counts(buy, sell, neutral=0):
    total = buy + sell + neutral
    if total == 0:
        return "NEUTRAL"
    score = (buy - sell) / total
    if score >= 0.7:
        return "STRONG BUY"
    if score >= 0.25:
        return "BUY"
    if score <= -0.7:
        return "STRONG SELL"
    if score <= -0.25:
        return "SELL"
    return "NEUTRAL"


# ---------------- unified signal computation ----------------
def _unpack_bars(data):
    """Accept either a list of close floats or a list of bar dicts [{'c', optional 'o','h','l','v'}]."""
    if not data:
        return [], None, None, None
    if isinstance(data[0], dict):
        closes = [float(b["c"]) for b in data]
        vols = [int(b.get("v") or 0) for b in data]
        # Only use H/L indicators when enough recent bars actually have real high/low values
        tail = data[-35:]
        real_hl = sum(1 for b in tail if b.get("h") is not None and b.get("l") is not None and b["h"] >= b["l"] > 0)
        spread = any((b.get("h") or 0) > (b.get("l") or 0) for b in tail)
        if real_hl >= 20 and spread:
            highs = [float(b["h"]) if b.get("h") else float(b["c"]) for b in data]
            lows = [float(b["l"]) if b.get("l") else float(b["c"]) for b in data]
        else:
            highs = lows = None
        return closes, highs, lows, vols
    return [float(x) for x in data], None, None, None


def compute_signal(data):
    """Compute the full technical verdict from daily closes or OHLCV bars (no network)."""
    closes, highs, lows, vols = _unpack_bars(data)
    n = len(closes)
    base = {
        "source": "computed", "rsi": None, "macd": None, "macd_signal": None, "macd_hist": None,
        "ma_buy": 0, "ma_sell": 0, "ind_buy": 0, "ind_sell": 0, "bars": n, "reliable": 0,
        "verdict": "NEUTRAL", "adx": None, "plus_di": None, "minus_di": None, "atr": None, "atr_pct": None,
        "avg_vol20": None, "vol_ratio": None, "indicators": {}, "mas": {}, "ohlc": bool(highs),
    }
    if n < MIN_BARS:
        return base

    r = rsi(closes)
    m, msig, mhist = macd_full(closes)
    srsi = stoch_rsi(closes)
    rc = roc(closes)
    mb, ms, ma_detail = ma_tally(closes)

    ind_map = {}

    def _add(name, val, sig, digits=3):
        if val is not None and sig is not None:
            ind_map[name] = {"value": round(val, digits), "signal": sig}

    _add("RSI", r, rsi_signal(r), 2)
    _add("MACD", m, macd_signal(m), 4)
    _add("STOCHRSI", srsi, _bounded_osc_signal(srsi, 20.0, 80.0, 50.0), 2)
    _add("ROC", rc, zero_line_signal(rc), 2)

    adx_val = pdi = mdi = atr_val = atr_pct = None
    if highs is not None and lows is not None:
        st_k, _st_d = stoch(highs, lows, closes)
        adx_val, pdi, mdi = adx(highs, lows, closes)
        wr = williams_r(highs, lows, closes)
        cc = cci(highs, lows, closes)
        uo = ultimate_oscillator(highs, lows, closes)
        bbp = bull_bear_power(highs, lows, closes)
        atr_val = atr(highs, lows, closes)
        atr_pct = (atr_val / closes[-1] * 100.0) if (atr_val is not None and closes[-1] > 0) else None
        _add("STOCH", st_k, _bounded_osc_signal(st_k, 20.0, 80.0, 50.0), 2)
        _add("ADX", adx_val, adx_signal(adx_val, pdi, mdi), 2)
        _add("WILLIAMS", wr, williams_signal(wr), 2)
        _add("CCI", cc, cci_signal(cc), 2)
        _add("UO", uo, _bounded_osc_signal(uo, 30.0, 70.0, 50.0), 2)
        _add("BBP", bbp, zero_line_signal(bbp), 4)
        if atr_val is not None:
            ind_map["ATR"] = {"value": round(atr_val, 4), "signal": "Volatility"}

    counted = {k: v for k, v in ind_map.items() if k != "ATR"}
    ib = sum(1 for v in counted.values() if v["signal"] == "Buy")
    is_ = sum(1 for v in counted.values() if v["signal"] == "Sell")
    ind_neutral = sum(1 for v in counted.values() if v["signal"] == "Neutral")
    ma_neutral = sum(1 for _, sig in ma_detail.values() if sig == "Neutral")
    neutral = ind_neutral + ma_neutral

    avg_vol, vol_ratio = volume_stats(vols) if vols else (None, None)

    base.update(
        rsi=round(r, 3) if r is not None else None,
        macd=round(m, 4) if m is not None else None,
        macd_signal=round(msig, 4) if msig is not None else None,
        macd_hist=round(mhist, 4) if mhist is not None else None,
        ma_buy=mb, ma_sell=ms, ind_buy=ib, ind_sell=is_,
        reliable=1, verdict=verdict_from_counts(mb + ib, ms + is_, neutral),
        adx=round(adx_val, 2) if adx_val is not None else None,
        plus_di=round(pdi, 2) if pdi is not None else None,
        minus_di=round(mdi, 2) if mdi is not None else None,
        atr=round(atr_val, 4) if atr_val is not None else None,
        atr_pct=round(atr_pct, 2) if atr_pct is not None else None,
        avg_vol20=int(round(avg_vol)) if avg_vol is not None else None,
        vol_ratio=round(vol_ratio, 2) if vol_ratio is not None else None,
        indicators=ind_map, mas=ma_detail,
    )
    return base


def evaluate_trend_momentum(data, min_avg_vol=10000):
    """Trend + Momentum algorithm built on official PSX OHLCV history.

    Returns dict: action ('BUY'|'SELL'|'HOLD'), score (0..100), verdict, reasons[], signal{}.
    """
    sig = compute_signal(data)
    closes, _, _, _ = _unpack_bars(data)
    if not sig["reliable"] or len(closes) < MIN_BARS:
        return {"action": "HOLD", "score": 0.0, "verdict": sig["verdict"],
                "reasons": ["Not enough price history yet"], "signal": sig}

    price = closes[-1]
    e20 = ema(closes, 20)
    s50 = sma(closes, 50)
    mom20 = (closes[-1] / closes[-21] - 1.0) * 100.0 if len(closes) > 21 and closes[-21] else None
    day_chg = (closes[-1] / closes[-2] - 1.0) * 100.0 if len(closes) >= 2 and closes[-2] else 0.0

    mb, ms = sig["ma_buy"], sig["ma_sell"]
    ib, is_ = sig["ind_buy"], sig["ind_sell"]
    ma_tot = mb + ms
    ind_tot = ib + is_
    rsi_v = sig["rsi"]
    macd_v = sig["macd"]
    adx_v, pdi, mdi = sig["adx"], sig["plus_di"], sig["minus_di"]
    vol_r, avg_v = sig["vol_ratio"], sig["avg_vol20"]

    # Score (0..100) combining MA breadth, indicator consensus, RSI zone, trend strength, momentum, volume
    ma_pts = 25.0 * (mb / ma_tot if ma_tot else 0.5)
    ind_pts = 20.0 * (ib / ind_tot if ind_tot else 0.5)
    if rsi_v is None:
        rsi_pts = 7.5
    elif 45.0 <= rsi_v <= 68.0:
        rsi_pts = 15.0
    elif 35.0 <= rsi_v < 45.0:
        rsi_pts = 10.0
    elif 68.0 < rsi_v <= 75.0:
        rsi_pts = 7.0
    else:
        rsi_pts = 0.0
    trend_pts = 0.0
    if e20 and price > e20:
        trend_pts += 7.5
    if s50 and price > s50:
        trend_pts += 7.5
    elif s50 is None and e20 and price > e20:
        trend_pts += 5.0
    if adx_v is not None and adx_v >= 20.0 and pdi is not None and mdi is not None and pdi > mdi:
        trend_pts = min(15.0, trend_pts + 3.0)
    mom_pts = 0.0
    if macd_v is not None and macd_v > 0:
        mom_pts += 7.5
    if mom20 is not None and mom20 > 0:
        mom_pts += 7.5 * min(mom20, 15.0) / 15.0
    vol_pts = 5.0 if vol_r is None else (10.0 if vol_r >= 1.2 else 7.0 if vol_r >= 0.8 else 3.0)
    penalty = -10.0 if day_chg >= 5.0 else 0.0
    score = round(max(0.0, min(100.0, ma_pts + ind_pts + rsi_pts + trend_pts + mom_pts + vol_pts + penalty)), 1)

    reasons = []
    trend_up = bool(e20 and price > e20 and (s50 is None or price > s50))
    trend_strong = adx_v is None or (adx_v >= 18.0 and (pdi or 0) >= (mdi or 0))
    rsi_healthy = rsi_v is not None and 40.0 <= rsi_v <= 68.0
    macd_pos = macd_v is not None and macd_v > 0
    liquid_ok = avg_v is None or min_avg_vol <= 0 or avg_v >= min_avg_vol
    not_chasing = day_chg < 5.0

    if sig["verdict"] == "STRONG SELL" or (e20 and price < e20 and s50 and price < s50 and macd_v is not None and macd_v < 0 and (rsi_v or 50) < 45):
        action = "SELL"
        reasons.append(f"Bearish trend/momentum ({sig['verdict']}, MAs {mb}b/{ms}s, RSI {rsi_v})")
    elif (sig["verdict"] in ("STRONG BUY", "BUY") and mb >= ms + 4 and trend_up and trend_strong
          and rsi_healthy and macd_pos and liquid_ok and not_chasing and score >= 60.0):
        action = "BUY"
        reasons.append(f"Uptrend + momentum confirmed (score {score}, MAs {mb}b/{ms}s, RSI {rsi_v})")
        if adx_v is not None:
            reasons.append(f"ADX {adx_v} (+DI {pdi} > -DI {mdi})")
        if vol_r is not None and vol_r >= 1.1:
            reasons.append(f"Volume {vol_r}x 20d average")
    else:
        action = "HOLD"
        if not trend_up:
            reasons.append("Price not above trend averages (EMA20/SMA50)")
        if not rsi_healthy and rsi_v is not None:
            reasons.append(f"RSI {rsi_v} outside healthy 40-68 entry zone")
        if not macd_pos:
            reasons.append("MACD not positive")
        if not trend_strong and adx_v is not None:
            reasons.append(f"Weak/bearish trend strength (ADX {adx_v})")
        if not liquid_ok:
            reasons.append(f"Thin volume (20d avg {avg_v:,} < {min_avg_vol:,})")
        if not not_chasing:
            reasons.append(f"Already up {day_chg:+.1f}% today (avoiding chase)")
        if not reasons:
            reasons.append(f"{sig['verdict']} (score {score})")

    return {"action": action, "score": score, "verdict": sig["verdict"], "reasons": reasons, "signal": sig}


def volatility_pct(closes, window=90):
    """Sample standard deviation of daily % returns over the last `window` returns."""
    c = closes[-(window + 1):]
    rets = [(c[i] - c[i - 1]) / c[i - 1] * 100 for i in range(1, len(c)) if c[i - 1] > 0]
    if len(rets) < 20:
        return None
    return statistics.stdev(rets)
