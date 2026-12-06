"""Guided trade ticket for a manual buy: smart levels, 1%-rule position sizing, and pre-trade coaching.

Nothing here places an order. `plan()` works everything out from the stock and the profile, the page shows it, and the
ordinary buy then saves the stop-loss and target with the position (see trading.place_order).

Levels
  entry   the price now (a market buy fills at the price now, so the entry is not editable)
  stop    1.5 x the stock's 20-day average daily range below the entry (kept between 2% and 7.5%), or the price the person types
  target  2 x the stop distance above the entry (a 2.0:1 reward-to-risk), or the price the person types
Sizing (the 1% rule)
  shares = floor(total equity x risk% / (entry - stop)),  risk% = 0.5 (safe), 1.0 (standard) or 2.0 (aggressive)
  Total equity = cash + market value of every position. The share count is cut to what the cash can pay for, with the charges, and the screen says so.
  Max loss at the stop = shares x (entry - stop); it leaves out the charges of buying and selling.
Coaching (warnings, never a refusal, except for not having the cash)
  KSE-100 in a downtrend; a High Risk stock; the sector would pass 30% of everything invested; reward under 1.5x the risk;
  more than 2% of equity at risk; a position over the profile's max allocation per stock.
Everything is for learning with simulated money; none of it is investment advice.
"""
import math
from . import charges, db, horizon, nccpl, risk, topstocks, trading
from .util import now_pkt, pkr, safe_symbol, to_p

RISK_OPTIONS = ((0.5, "Safe"), (1.0, "Standard"), (2.0, "Aggressive"))
TARGET_R = 2.0                      # the target sits this many stop-distances above the entry
SECTOR_LIMIT_PCT = 30.0
MIN_REWARD_RISK = 1.5
AGGRESSIVE_RISK_PCT = 2.0


def _r2(x):
    return round(float(x) + 1e-9, 2)


def _fee(shares, price_p):
    return charges.compute("BUY", shares, price_p, now_pkt().date().isoformat())["total_p"] if shares > 0 else 0


def affordable(cash_p, price_p):
    """The most shares the cash can pay for, charges included."""
    n = int(cash_p // price_p) if price_p else 0
    if n <= 0:
        return 0
    rate = _fee(n, price_p) / (n * price_p)
    n = int(cash_p // (price_p * (1 + rate)))
    while n > 0 and n * price_p + _fee(n, price_p) > cash_p:
        n -= 1
    return max(n, 0)


def size(equity, risk_pct, entry, stop):
    """Shares = floor(equity x risk% / (entry - stop)); 0 when the stop is not below the entry."""
    per = entry - stop
    if per <= 0 or equity <= 0:
        return 0
    return int(math.floor(equity * risk_pct / 100.0 / per + 1e-9))


def default_levels(symbol, entry):
    """(stop price, stop %, target price, target %, how the stop was worked out)."""
    pct, basis = topstocks.stop_distance(topstocks._stats(symbol))
    stop = min(_r2(entry * (1 - pct / 100)), _r2(entry - 0.01))
    stop = max(stop, 0.01)
    dist = entry - stop
    target = _r2(entry + TARGET_R * dist)
    return stop, pct, target, basis


def _sector_exposure(pid, symbol, raw_sector):
    """(label, invested in that sector now, total invested now) in PKR, or None when the stock's sector is unknown."""
    raw = str(raw_sector or "").strip().upper()
    if not raw:
        return None
    rows = db.rows("SELECT h.symbol, h.cost_p, c.sector FROM holdings h LEFT JOIN companies c ON c.symbol=h.symbol WHERE h.profile_id=?", (pid,))
    total = sum(r["cost_p"] for r in rows)
    same = sum(r["cost_p"] for r in rows if str(r["sector"] or "").strip().upper() == raw)
    return nccpl.sector_for(raw_sector)[1], pkr(same), pkr(total)


def plan(pid, symbol, shares=None, risk_pct=None, stop=None, target=None):
    """Everything the ticket shows for a buy of `symbol` in profile `pid`.

    Give `risk_pct` (0.5 / 1 / 2) to have the share count worked out, or `shares` to use that count; with neither, the standard 1% is used.
    `stop` / `target` are PKR prices the person typed; leave them out for the automatic levels."""
    symbol = safe_symbol(symbol)
    p = trading.get_profile(pid)
    comp = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if not comp or not comp["price_p"]:
        raise ValueError(f"{symbol} has no price yet. Refresh the market data first")
    entry = pkr(comp["price_p"])
    auto_stop, auto_pct, auto_target, basis = default_levels(symbol, entry)
    stop = auto_stop if stop in (None, "") else _r2(float(stop))
    if not 0 < stop < entry:
        raise ValueError(f"The stop-loss must be above zero and below the entry price (PKR {entry:,.2f})")
    target = _r2(entry + TARGET_R * (entry - stop)) if target in (None, "") else _r2(float(target))
    if target <= entry:
        raise ValueError(f"The target must be above the entry price (PKR {entry:,.2f})")
    per_share = _r2(entry - stop)
    pf = trading.portfolio(pid)
    sc = pf["scorecard"]
    equity, cash_p = sc["equity"], to_p(sc["available_cash"])
    cap = affordable(cash_p, comp["price_p"])

    def for_risk(r):
        n = size(equity, r, entry, stop)
        return min(n, cap), n > cap

    options = []
    for r, label in RISK_OPTIONS:
        n, capped = for_risk(r)
        options.append({"risk_pct": r, "label": label, "shares": n, "capped": capped, "order_value": _r2(n * entry), "max_loss": _r2(n * (entry - stop))})
    if shares not in (None, ""):
        n, capped, used = int(shares), False, None
        if n < 0:
            raise ValueError("Shares cannot be negative")
    else:
        used = float(risk_pct) if risk_pct not in (None, "") else 1.0
        if used <= 0 or used > 10:
            raise ValueError("Risk must be more than 0% and at most 10% of your money")
        n, capped = for_risk(used)
    value = _r2(n * entry)
    fee = pkr(_fee(n, comp["price_p"]))
    max_loss = _r2(n * (entry - stop))
    reward = _r2(n * (target - entry))
    rr = round((target - entry) / (entry - stop), 2)
    risk_of_equity = round(max_loss / equity * 100, 2) if equity else 0.0
    st = topstocks._stats(symbol)
    tier, tier_label, tier_why = risk.screen_tier(entry * (comp["volume"] or 0), st["vol20"])
    trend = topstocks.trend_now()
    sector = _sector_exposure(pid, symbol, comp["sector"])
    hz = horizon.cached(symbol)
    held = db.row("SELECT shares, cost_p FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol))
    held_value = pkr(held["shares"] * comp["price_p"]) if held else 0.0

    warnings = []

    def warn(wid, text, level="warn"):
        warnings.append({"id": wid, "level": level, "text": text})

    if trend["label"] == "Downtrend":
        warn("weak_market", f"Weak market: the KSE-100 is in a downtrend ({trend['above_pct']}% of its stocks are above their 20-day average). Consider 0.5% risk.")
    if tier == "high":
        warn("high_risk", f"High Risk stock. {tier_why}")
    exposure = None
    if sector and n > 0 and sector[2] > 0:                     # with nothing else invested, any first buy is 100% of it, so there is nothing to compare
        label, same, total = sector
        exposure = round((same + value) / (total + value) * 100, 1)
        if exposure > SECTOR_LIMIT_PCT:
            warn("sector", f"Sector concentration: with this trade {label} would be {exposure:.0f}% of everything you have invested (the usual ceiling is {SECTOR_LIMIT_PCT:g}%).")
    if n > 0 and rr < MIN_REWARD_RISK:
        warn("reward_risk", f"The reward is only {rr:.1f}x the risk. Aim for {TARGET_R:g}x or more.")
    if risk_of_equity > AGGRESSIVE_RISK_PCT + 1e-9:
        warn("risk_size", f"This trade risks {risk_of_equity:.1f}% of your money. More than {AGGRESSIVE_RISK_PCT:g}% on one trade is aggressive.")
    after = round((held_value + value) / equity * 100, 1) if equity else 0.0
    if n > 0 and p["max_alloc_pct"] and after > p["max_alloc_pct"]:
        warn("allocation", f"{symbol} would be {after:.1f}% of your money, above this profile's limit of {p['max_alloc_pct']:g}% per stock.")
    if n > 0 and value + fee > pkr(cash_p) + 1e-9:
        warn("cash", f"Not enough cash: this needs PKR {value + fee:,.2f} including charges and you have PKR {pkr(cash_p):,.2f}.", "block")
    if n == 0 and shares in (None, ""):
        warn("no_shares", "At this risk, the stop is too wide for even one share" + (" with your cash" if cap == 0 else "") + ". Move the stop closer or pick a bigger risk.", "info")

    return {
        "symbol": symbol, "name": comp["name"], "sector": nccpl.sector_for(comp["sector"])[1], "change_pct": comp["change_pct"],
        "entry": entry, "stop": {"price": stop, "pct": round((entry - stop) / entry * 100, 2), "loss_per_share": per_share},
        "target": {"price": target, "pct": round((target - entry) / entry * 100, 2), "gain_per_share": _r2(target - entry)},
        "reward_risk": rr, "auto": {"stop": auto_stop, "stop_pct": auto_pct, "target": auto_target, "basis": basis},
        "equity": equity, "cash": pkr(cash_p), "max_shares_for_cash": cap, "risk_options": options,
        "sizing": {"risk_pct": used if shares in (None, "") else None, "shares": n, "capped_by_cash": capped, "order_value": value, "fee_est": fee,
                   "total_cost": _r2(value + fee), "max_loss": max_loss, "reward": reward, "risk_of_equity_pct": risk_of_equity, "position_pct_after": after},
        "risk": {"tier": tier, "label": tier_label, "why": tier_why}, "market": trend,
        "sector_exposure": None if not sector else {"sector": sector[0], "invested": sector[1], "total_invested": sector[2], "after_pct": exposure},
        "horizon": {k: hz[k] for k in ("horizon", "label", "fit", "reasons", "plan")},
        "warnings": warnings, "can_buy": not any(w["level"] == "block" for w in warnings) and n > 0,
    }


# ---------------- tracking the saved stops and targets ----------------
STALE_QUOTE_MIN = 20


def run_checks():
    """Tell the person (a Timeline alert, which the phone feed and push pick up) when a position's price reaches its saved stop-loss or target.
    For a trailing plan the stop is the highest price since the buy minus the trail. Once per level: buying more shares with a new ticket sets the
    levels again. This check never sells; selling a horizon plan is the autopilot's job (pipeline.exits), and only for positions it may sell."""
    from . import horizon
    from .util import age_minutes
    horizon.track_peaks()
    fired = 0
    for h in db.rows("SELECT h.*, c.price_p AS px, c.quote_updated qu FROM holdings h JOIN companies c ON c.symbol=h.symbol "
                     "WHERE (h.stop_p IS NOT NULL OR h.target_p IS NOT NULL)"):
        age = age_minutes(h["qu"])
        if not h["px"] or age is None or age > STALE_QUOTE_MIN:
            continue
        stop = horizon.effective_stop(h)
        hit = None
        if stop and pkr(h["px"]) <= stop and not h["stop_hit"]:
            kind = "trailing stop" if h["trail_pct"] and stop > pkr(h["stop_p"] or 0) else "stop"
            hit = ("stop_hit", f"Stop-loss reached: {h['symbol']} is PKR {pkr(h['px']):,.2f}, at or below your {kind} of PKR {stop:,.2f}. "
                               + ("Its horizon plan applies: the autopilot sells it when Auto-sell is on. " if h["horizon"] and not h["manual_lock"] else "Nothing was sold: decide whether to sell."))
        elif h["target_p"] and h["px"] >= h["target_p"] and not h["target_hit"]:
            hit = ("target_hit", f"Target reached: {h['symbol']} is PKR {pkr(h['px']):,.2f}, at or above your target of PKR {pkr(h['target_p']):,.2f}. "
                                 + ("Its horizon plan applies: the autopilot sells it when Auto-sell is on. " if h["horizon"] and not h["manual_lock"] else "Nothing was sold: decide whether to take the profit."))
        if hit:
            with db.tx() as c:
                c.execute(f"UPDATE holdings SET {hit[0]}=1 WHERE profile_id=? AND symbol=?", (h["profile_id"], h["symbol"]))
            db.log_event(h["profile_id"], "alert", hit[1], {"children": [{"t": hit[1], "k": "warn" if hit[0] == "stop_hit" else "info"}]})
            fired += 1
    return fired
