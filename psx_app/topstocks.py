"""Top-10 lists for the Stock Detail page.

Four ways to rank the market, all from data the app already stores:
  setups   the same 0-100 score auto-buy uses (moving averages, RSI, MACD, 20-day momentum, volatility);
           stocks with a SELL signal are left out
  traded   highest share volume in the latest PSX session
  gainers  biggest rise in the latest session
  losers   biggest fall in the latest session
"""
import time
from . import db, signals, scanner, risk
from .util import pkr

KINDS = {
    "setups": ("Best set-ups", "Ranked by the same 0-100 score that auto-buy uses: moving averages, RSI, MACD, 20-day momentum and volatility. Stocks with a SELL signal are left out."),
    "traded": ("Most traded", "Highest number of shares traded in the latest PSX session."),
    "gainers": ("Top gainers", "Biggest price rise in the latest PSX session."),
    "losers": ("Top losers", "Biggest price fall in the latest PSX session."),
}
LIMIT = 10
_CACHE_SECONDS = 300
_cache = {}


def _ranked_setups(shariah_only):
    """Score every stock that has a stored signal. Reading each stock's history makes this the slow list, so it is kept for 5 minutes."""
    hit = _cache.get(shariah_only)
    if hit and time.time() - hit[0] < _CACHE_SECONDS:
        return hit[1]
    out = []
    for c in db.rows("SELECT * FROM companies WHERE price_p>0"):
        if shariah_only and c["shariah"] != "Islamic":
            continue
        sig = signals.best(c["symbol"])
        if not sig or not sig.get("reliable") or sig.get("verdict") in ("SELL", "STRONG SELL"):
            continue
        mom = scanner._features(c["symbol"])
        sc = scanner.score(sig.get("ma_buy"), sig.get("ma_sell"), sig.get("rsi"), sig.get("macd"), mom, c["volatility"], c["change_pct"])
        out.append((sc, c, sig))
    out.sort(key=lambda x: (-x[0], x[1]["symbol"]))
    _cache[shariah_only] = (time.time(), out[:LIMIT])
    return _cache[shariah_only][1]


def _plain(kind, shariah_only):
    where = {"traded": "volume>0", "gainers": "change_pct>0", "losers": "change_pct<0"}[kind]
    order = {"traded": "volume DESC", "gainers": "change_pct DESC", "losers": "change_pct ASC"}[kind]
    out = []
    for c in db.rows(f"SELECT * FROM companies WHERE price_p>0 AND {where} ORDER BY {order}, symbol"):
        if shariah_only and c["shariah"] != "Islamic":
            continue
        out.append((None, c, signals.best(c["symbol"]) or {}))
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
    ranked = _ranked_setups(shariah_only) if kind == "setups" else _plain(kind, shariah_only)
    low, high = db.get_setting("low_vol"), db.get_setting("high_vol")
    items = []
    for i, (sc, c, sig) in enumerate(ranked, 1):
        tier, why = risk.explain(c, low, high)
        items.append({"rank": i, "symbol": c["symbol"], "name": c["name"], "price": pkr(c["price_p"]), "change_pct": c["change_pct"],
                      "volume": c["volume"], "score": sc, "verdict": sig.get("verdict"), "signal_source": sig.get("source"),
                      "risk": tier, "risk_label": risk.LABEL[tier], "risk_why": why, "held": c["symbol"] in held})
    label, about = KINDS[kind]
    return {"kind": kind, "label": label, "about": about, "items": items, "shariah_only": shariah_only,
            "kinds": [{"id": k, "label": v[0]} for k, v in KINDS.items()]}
