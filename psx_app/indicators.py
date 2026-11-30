"""Deterministic technical indicators (no LLM). Mirrors the Investing.com layout:
RSI(14), MACD(12,26) and a Buy/Sell tally over simple+exponential MA5..MA200."""
import statistics

PERIODS = (5, 10, 20, 50, 100, 200)
MIN_BARS = 35  # enough for RSI(14) and MACD(12,26) to be meaningful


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


def rsi(v, n=14):
    if len(v) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = v[i] - v[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(v)):
        d = v[i] - v[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 50.0 if ag == 0 else 100.0
    return 100.0 - 100.0 / (1 + ag / al)


def macd(v, fast=12, slow=26):
    ef, es = ema_list(v, fast), ema_list(v, slow)
    if not ef or not es:
        return None
    return ef[-1] - es[-1]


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


def compute_signal(closes):
    """Local computed verdict from daily closes (fallback / discovery list)."""
    n = len(closes)
    base = {"source": "computed", "rsi": None, "macd": None, "ma_buy": 0, "ma_sell": 0,
            "ind_buy": 0, "ind_sell": 0, "bars": n, "reliable": 0, "verdict": "NEUTRAL"}
    if n < MIN_BARS:
        return base
    r, m = rsi(closes), macd(closes)
    mb, ms, _ = ma_tally(closes)
    ib = sum(s == "Buy" for s in (rsi_signal(r), macd_signal(m)))
    is_ = sum(s == "Sell" for s in (rsi_signal(r), macd_signal(m)))
    total_n = mb + ms
    neutral = max(0, (total_n + 2) - (mb + ms + ib + is_))
    base.update(rsi=round(r, 3), macd=round(m, 4), ma_buy=mb, ma_sell=ms, ind_buy=ib, ind_sell=is_,
                reliable=1, verdict=verdict_from_counts(mb + ib, ms + is_, neutral))
    return base


def volatility_pct(closes, window=90):
    """Sample standard deviation of daily % returns over the last `window` returns."""
    c = closes[-(window + 1):]
    rets = [(c[i] - c[i - 1]) / c[i - 1] * 100 for i in range(1, len(c)) if c[i - 1] > 0]
    if len(rets) < 20:
        return None
    return statistics.stdev(rets)
