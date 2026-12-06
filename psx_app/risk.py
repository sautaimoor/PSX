"""Risk tier of each holding (high / mid / low / not rated), with the reason in plain words.

It reuses the rating the rest of the app already uses (classify.py: how much the price swings day to day, and whether
the stock is a large, dividend-paying index member), so the tier here always agrees with the Auto-buy "Risk allowed"
setting. The tier is about the stock, not about how big the position is; position size is shown separately as the
share of the portfolio.
"""
from . import db, classify

TIERS = ("high", "mid", "low", "unrated")           # display order: the stocks that need watching come first
FROM_RATING = {"HIGH": "high", "MEDIUM": "mid", "SAFE": "low"}
LABEL = {"high": "High risk", "mid": "Mid risk", "low": "Low risk", "unrated": "Not rated yet"}
MIN_DAYS = 21               # indicators.volatility_pct needs 20 daily returns, so 21 closing prices


def _fmt(x):
    return f"{x:.1f}"


def explain(row, low, high):
    """(tier key, one-sentence reason) for a companies row (dict) or None."""
    if not row:
        return "unrated", "This stock is not in the market list the app tracks, so its risk cannot be measured."
    vol, bars = row.get("volatility"), row.get("bars") or 0
    # classified now with the thresholds currently in settings, so a changed threshold shows here at once
    rating = classify.tier_for(vol, row.get("in_kse30"), row.get("in_psxdiv20"), row.get("in_kse100"), low=low, high=high)
    tier = FROM_RATING.get(rating, "unrated")
    if tier == "unrated" or vol is None:
        return "unrated", f"Only {bars} days of price history so far; at least {MIN_DAYS} are needed to measure how much it swings."
    if tier == "high":
        return tier, f"Its price swings a lot: about {_fmt(vol)}% a day (high risk starts at {high:g}%)."
    if tier == "low":
        member = "KSE-30" if row.get("in_kse30") else "PSX Dividend 20"
        return tier, f"Small daily swings (about {_fmt(vol)}%, under {low:g}%) and it is in the {member}."
    if vol < low:
        return tier, (f"Its swings are small (about {_fmt(vol)}% a day) but it is not in the KSE-30 or PSX Dividend 20, "
                      "so it is not rated low risk.")
    return tier, f"Moderate swings: about {_fmt(vol)}% a day (between {low:g}% and {high:g}%)."


def annotate(pf, max_alloc_pct=None):
    """Add risk details to every holding of a trading.portfolio() result and return the same dict.

    Holding fields added: risk, risk_label, risk_why, vol_pct, history_days, weight_pct (share of the whole portfolio,
    cash included), over_limit (bigger than the profile's max allocation per stock).
    pf["risk_mix"] gives, per tier, how many holdings and what share of the invested value they make up.
    """
    low, high = db.get_setting("low_vol"), db.get_setting("high_vol")
    holds = pf["holdings"]
    rows = {}
    if holds:
        marks = ",".join("?" * len(holds))
        rows = {r["symbol"]: r for r in db.rows(
            f"SELECT symbol, volatility, tier, bars, in_kse30, in_psxdiv20, in_kse100 FROM companies WHERE symbol IN ({marks})",
            tuple(h["symbol"] for h in holds))}
    equity = pf["scorecard"]["equity"] or 0
    total = sum(h["value"] for h in holds) or 0
    mix = {t: {"count": 0, "value": 0.0, "pct": 0.0, "symbols": []} for t in TIERS}
    for h in holds:
        row = rows.get(h["symbol"])
        tier, why = explain(row, low, high)
        h.update(risk=tier, risk_label=LABEL[tier], risk_why=why,
                 vol_pct=None if not row or row.get("volatility") is None else round(row["volatility"], 2),
                 history_days=(row or {}).get("bars") or 0,
                 weight_pct=round(h["value"] / equity * 100, 1) if equity else 0.0)
        h["over_limit"] = bool(max_alloc_pct and h["weight_pct"] > max_alloc_pct)
        m = mix[tier]
        m["count"] += 1
        m["value"] = round(m["value"] + h["value"], 2)
        m["symbols"].append(h["symbol"])
    for m in mix.values():
        m["pct"] = round(m["value"] / total * 100, 1) if total else 0.0
    holds.sort(key=lambda h: (TIERS.index(h["risk"]), -h["value"]))
    pf["risk_mix"] = mix
    pf["risk_limits"] = {"low_vol": low, "high_vol": high, "max_alloc_pct": max_alloc_pct}
    return pf


# ---- the screener's own tiers: how easily the stock trades, and how much it swung in the last 20 days ----
SCREEN_LABEL = {"low": "Low Risk", "mid": "Medium Risk", "high": "High Risk"}
TURNOVER_LOW_MIN = 50_000_000       # Low Risk needs more than this many PKR traded in the session ...
TURNOVER_MID_MIN = 10_000_000       # ... Medium needs at least this many; under it the stock is High Risk
SCREEN_FLOOR = 5_000_000            # under this a stock is not a "best set-up" at all (Speculative / Low Vol list)


def _m(x):
    return f"PKR {x / 1e6:.1f}M" if x >= 1e6 else f"PKR {x / 1e3:.0f}K"


def screen_tier(turnover, vol20, low=None, high=None):
    """(tier key, label, plain-words reason) from today's turnover (price x volume, PKR) and the 20-day volatility (% a day).

    High Risk   turnover under PKR 10M, or 20-day volatility at/above the `high_vol` setting (default 2.5%).
    Low Risk    turnover over PKR 50M and 20-day volatility under the `low_vol` setting (default 1.5%).
    Medium Risk everything else (10M to 50M, or over 50M with ordinary swings).
    A stock whose volatility cannot be measured yet (under 21 days of prices) can never be Low Risk.
    """
    low = db.get_setting("low_vol") if low is None else low
    high = db.get_setting("high_vol") if high is None else high
    t = float(turnover or 0)
    vol_txt = "its 20-day swings cannot be measured yet" if vol20 is None else f"it swings about {vol20:.1f}% a day"
    if t < TURNOVER_MID_MIN:
        return "high", SCREEN_LABEL["high"], f"Thin trading: only {_m(t)} changed hands (under PKR 10M), so it can be hard to sell at a fair price; {vol_txt}."
    if vol20 is not None and vol20 >= high:
        return "high", SCREEN_LABEL["high"], f"Big swings: about {vol20:.1f}% a day over 20 days (high risk starts at {high:g}%); turnover {_m(t)}."
    if t > TURNOVER_LOW_MIN and vol20 is not None and vol20 < low:
        return "low", SCREEN_LABEL["low"], f"Heavily traded ({_m(t)}) and calm: about {vol20:.1f}% a day over 20 days (under {low:g}%)."
    why = f"Turnover {_m(t)}; {vol_txt}."
    return "mid", SCREEN_LABEL["mid"], why + (" Low Risk needs over PKR 50M turnover and calm swings." if t <= TURNOVER_LOW_MIN or vol20 is None or vol20 >= low else "")
