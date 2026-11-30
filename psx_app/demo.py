"""Synthetic data for PSX_DEMO=1. Clearly fake symbols (DEMxx); never mixed with live data."""
import hashlib
import math
import random
from functools import lru_cache
from datetime import timedelta
from . import config
from .util import now_pkt

N = 36


def symbols():
    return [f"DEM{i:02d}" for i in range(1, N + 1)]


def _seed(s):
    return int(hashlib.md5(s.encode()).hexdigest()[:8], 16)


def _vol(sym):
    i = int(sym[3:])
    return 0.7 + (i % 9) * 0.45   # 0.7% .. 4.3% daily


@lru_cache(maxsize=None)
def _eod(sym, days):
    rng = random.Random(_seed(sym))
    p = 50 + rng.random() * 400
    d = now_pkt().date() - timedelta(days=days * 7 // 5 + 2)
    bars = []
    drift = (rng.random() - 0.45) * 0.002
    while d <= now_pkt().date() - timedelta(days=1):
        if d.weekday() < 5:
            p = max(5.0, p * (1 + drift + rng.gauss(0, _vol(sym) / 100)))
            bars.append({"d": d.isoformat(), "c": round(p, 2), "v": int(rng.random() * 2e6)})
        d += timedelta(days=1)
    return bars


def eod(sym, days=320):
    return [dict(b) for b in _eod(sym, days)]


def index_rows(code):
    out = []
    for s in symbols():
        i = int(s[3:])
        member = {"KSE100": i <= 30, "KSE30": i <= 12, "KMI30": i % 3 == 0,
                  "PSXDIV20": i % 4 == 1, "KMIALLSHR": i % 3 == 0 or i % 5 == 0}.get(code, False)
        if member:
            last = eod(s)[-1]["c"]
            rng = random.Random(_seed(s) + now_pkt().hour)
            price = round(last * (1 + rng.gauss(0, 0.005)), 2)
            out.append({"symbol": s, "name": f"Demo Company {i:02d} Ltd", "price": price,
                        "change_pct": round((price / last - 1) * 100, 2), "volume": 100000 + i * 1000, "ldcp": last})
    return out


def signal_from_closes(sym, closes):
    from . import indicators as ind
    s = ind.compute_signal(closes)
    s["source"] = "demo"
    return s


def news(sym):
    return [{"title": f"[DEMO] {sym}: sample headline about quarterly results", "url": "https://example.invalid/demo",
             "date": now_pkt().date().isoformat()}]
