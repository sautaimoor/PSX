"""Mock trading engine: profiles, orders (with fees + circuit limits), realized/unrealized P&L."""
import json
from datetime import date as _date, timedelta
from . import db, signals, ledger, charges
from .util import to_p, pkr, iso, now_pkt, safe_symbol

CIRCUIT_PCT = 7.4   # PSX daily limit is +/-7.5%; block trades that would hit a locked limit


class OrderError(Exception):
    pass


PROFILE_EDITABLE = {
    "shariah_only": int, "paused": int, "autopilot_on": int, "interval_min": int, "max_profit_pct": float,
    "max_loss_pct": float, "max_alloc_pct": float, "market_hours_only": int, "whatsapp_on": int, "manage_manual": int,
    "keep_if_strong": int, "trail_pct": float,
}


# ---------------- profiles ----------------
def create_profile(name, budget_pkr, shariah_only=False):
    name = (name or "").strip()
    if not name:
        raise OrderError("Profile name is required")
    cash = to_p(budget_pkr)
    if cash <= 0:
        raise OrderError("Budget must be positive")
    try:
        with db.tx() as c:
            cur = c.execute("INSERT INTO profiles(name,start_cash_p,cash_p,shariah_only,created) VALUES(?,?,?,?,?)",
                            (name, cash, cash, int(bool(shariah_only)), iso()))
            pid = cur.lastrowid
            ledger.add(c, pid, 0, "FUNDING", cash, cash, "Starting capital")
    except Exception as e:
        if "UNIQUE" in str(e):
            raise OrderError(f"A profile named '{name}' already exists")
        raise
    db.log_event(pid, "user", f"Created the profile with PKR {budget_pkr:,.2f}" + (" (Shariah-only)" if shariah_only else ""))
    return pid


def get_profile(pid):
    p = db.row("SELECT * FROM profiles WHERE id=?", (pid,))
    if not p:
        raise OrderError("Profile not found")
    return p


def list_profiles():
    return db.rows("SELECT * FROM profiles ORDER BY id")


def update_profile(pid, fields):
    get_profile(pid)
    sets, args = [], []
    for k, v in fields.items():
        if k == "name":
            v = str(v).strip()
            if not v:
                raise OrderError("Name cannot be empty")
            sets.append("name=?")
            args.append(v)
            continue
        if k not in PROFILE_EDITABLE:
            continue
        v = PROFILE_EDITABLE[k](v)
        if k == "interval_min" and not 1 <= v <= 1440:
            raise OrderError("Interval must be 1-1440 minutes")
        if k in ("max_profit_pct", "max_loss_pct") and not 0 < v <= 1000:
            raise OrderError(f"{k} must be greater than 0")
        if k == "max_loss_pct" and v >= 100:
            raise OrderError("Max loss must be below 100%")
        if k == "trail_pct" and not 0.5 <= v <= 100:
            raise OrderError("Protect-gains distance must be between 0.5 and 100 percentage points")
        if k == "max_alloc_pct" and not 1 <= v <= 100:
            raise OrderError("Max allocation must be 1-100%")
        sets.append(f"{k}=?")
        args.append(v)
    if sets:
        if "interval_min" in fields or "autopilot_on" in fields:
            sets.append("next_run=NULL")
        with db.tx() as c:
            c.execute(f"UPDATE profiles SET {', '.join(sets)} WHERE id=?", (*args, pid))


def reset_profile(pid):
    p = get_profile(pid)
    with db.tx() as c:
        c.execute("DELETE FROM holdings WHERE profile_id=?", (pid,))
        c.execute("DELETE FROM cooldowns WHERE profile_id=?", (pid,))
        c.execute("UPDATE price_orders SET status='cancelled', note='The profile was reset' WHERE profile_id=? AND status IN ('pending','filling')", (pid,))
        c.execute("UPDATE profiles SET cash_p=start_cash_p, epoch=epoch+1, next_run=NULL, last_review=NULL WHERE id=?", (pid,))
        if p["cash_p"] != p["start_cash_p"]:
            ledger.add(c, pid, p["epoch"] + 1, "RESET", p["start_cash_p"] - p["cash_p"], p["start_cash_p"],
                       "Profile reset: open positions cleared, cash restored to the capital base")
    db.log_event(pid, "user", f"Reset the profile to PKR {pkr(p['start_cash_p']):,.2f} (open positions cleared, history kept)")


def delete_profile(pid):
    """Permanently delete a profile and all its holdings, trades, ledger, orders, alerts, events, and kv configs."""
    p = get_profile(pid)
    with db.tx() as c:
        for tbl in ("holdings", "trades", "ledger", "watchlist", "cooldowns", "price_orders", "price_alerts", "events", "api_orders"):
            c.execute(f"DELETE FROM {tbl} WHERE profile_id=?", (pid,))
        c.execute("DELETE FROM kv WHERE key LIKE ? OR key LIKE ?", (f"%:{pid}", f"%:{pid}:%"))
        c.execute("DELETE FROM profiles WHERE id=?", (pid,))
    db.log_event(0, "profile", f"Profile deleted: {p['name']} (ID {pid})")
    return {"deleted": True, "id": pid, "name": p["name"]}


# ---------------- orders ----------------
HORIZONS = ("short", "medium", "long")


def place_order(pid, symbol, side, shares, source="MANUAL", reason="", price_p=None, stop_p=None, target_p=None, horizon=None, trail_pct=None, archetype="", regime=""):
    symbol = safe_symbol(symbol)
    side = (side or "").upper()
    try:
        shares = int(shares)
    except (TypeError, ValueError):
        raise OrderError("Shares must be a whole number")
    if side not in ("BUY", "SELL") or shares <= 0:
        raise OrderError("Order needs side BUY/SELL and a positive number of shares")
    if (stop_p or target_p or horizon or trail_pct) and side != "BUY":
        raise OrderError("A stop-loss, target and horizon can only be saved with a buy")
    if horizon is not None and horizon not in HORIZONS:
        raise OrderError("Horizon must be short, medium or long")
    if trail_pct is not None:
        try:
            trail_pct = float(trail_pct)
        except (TypeError, ValueError):
            raise OrderError("The trailing stop must be a number of percent")
        if not 0 < trail_pct < 50:
            raise OrderError("The trailing stop must be more than 0% and less than 50%")
    prev_owner = owners(pid).get(symbol) if side == "SELL" else None
    with db.tx() as c:
        p = c.execute("SELECT * FROM profiles WHERE id=?", (pid,)).fetchone()
        if not p:
            raise OrderError("Profile not found")
        if source != "MANUAL" and p["paused"]:
            raise OrderError("Profile is paused; automated orders are blocked")
        comp = c.execute("SELECT * FROM companies WHERE symbol=?", (symbol,)).fetchone()
        if not comp:
            raise OrderError(f"{symbol} is not in the discovered universe (run discovery first)")
        price = price_p or comp["price_p"]
        if not price:
            raise OrderError(f"No price available for {symbol}")
        chg = comp["change_pct"]
        h = c.execute("SELECT * FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol)).fetchone()
        gross = shares * price
        now_s = iso()
        ch = charges.compute(side, shares, price, now_s[:10])           # itemised, from the PSX Schedule of Charges (see charges.py)
        fee = ch["total_p"]
        buy_fee, buy_est = None, 0
        tr_arch, tr_reg, tr_hold, tr_entry, tr_hz, tr_exit = archetype or "", regime or "", 0, "", horizon or "", ""
        if side == "BUY":
            if p["shariah_only"] and comp["shariah"] != "Islamic":
                raise OrderError(f"{symbol} is not confirmed Shariah-compliant ({comp['shariah']}); profile is Shariah-only")
            if chg is not None and chg >= CIRCUIT_PCT:
                raise OrderError(f"{symbol} is at its upper circuit limit; buy orders can't fill")
            total = gross + fee
            if total > p["cash_p"]:
                raise OrderError(f"Not enough cash: need PKR {total/100:,.2f}, have PKR {p['cash_p']/100:,.2f}")
            if stop_p is not None and not 0 < int(stop_p) < price:
                raise OrderError(f"The stop-loss (PKR {int(stop_p) / 100:,.2f}) must be above zero and below the buy price (PKR {price / 100:,.2f})")
            if target_p is not None and int(target_p) <= price:
                raise OrderError(f"The target (PKR {int(target_p) / 100:,.2f}) must be above the buy price (PKR {price / 100:,.2f})")
            c.execute("UPDATE profiles SET cash_p=cash_p-? WHERE id=?", (total, pid))
            if h:
                keep_arch = tr_arch or (h["archetype"] or "")
                keep_reg = tr_reg or (h["regime"] or "")
                tr_arch, tr_reg = keep_arch, keep_reg
                c.execute("UPDATE holdings SET shares=shares+?, cost_p=cost_p+?, fee_p=?, manual_lock=?, archetype=?, regime=? WHERE profile_id=? AND symbol=?",
                          (shares, total, _held_fee(h) + fee, 1 if (source == "MANUAL" or h["manual_lock"]) else 0, keep_arch, keep_reg, pid, symbol))
                if stop_p is not None or target_p is not None:           # a new ticket replaces the levels of the position it adds to
                    c.execute("UPDATE holdings SET stop_p=?, target_p=?, stop_hit=0, target_hit=0, horizon=?, trail_pct=?, peak_p=MAX(COALESCE(peak_p,0),?) "
                              "WHERE profile_id=? AND symbol=?", (stop_p, target_p, horizon, trail_pct, price, pid, symbol))
            else:
                c.execute("INSERT INTO holdings(profile_id,symbol,shares,cost_p,manual_lock,opened,fee_p,stop_p,target_p,horizon,trail_pct,peak_p,archetype,regime,be_locked) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                          (pid, symbol, shares, total, 1 if source == "MANUAL" else 0, now_s, fee, stop_p, target_p, horizon, trail_pct, price, tr_arch, tr_reg))
            realized = 0
        else:
            if not h or h["shares"] < shares:
                raise OrderError(f"You hold {h['shares'] if h else 0} shares of {symbol}")
            if chg is not None and chg <= -CIRCUIT_PCT:
                raise OrderError(f"{symbol} is at its lower circuit limit; sell orders can't fill")
            from . import auto_learner
            tr_arch = (h["archetype"] or "") if "archetype" in h.keys() else ""
            tr_reg = (h["regime"] or "") if "regime" in h.keys() else ""
            tr_hz = (h["horizon"] or "") if "horizon" in h.keys() else ""
            tr_entry = h["opened"] or ""
            tr_hold = auto_learner.trading_days_held(tr_entry, now_s[:10])
            tr_exit = auto_learner.exit_kind_of(reason, source)
            proceeds = gross - fee
            cost_part = int(round(h["cost_p"] * shares / h["shares"]))
            held_fee, buy_est = _held_fee(h), (1 if h["fee_p"] is None else 0)
            buy_fee = held_fee if shares == h["shares"] else int(round(held_fee * shares / h["shares"]))
            realized = proceeds - cost_part
            c.execute("UPDATE profiles SET cash_p=cash_p+? WHERE id=?", (proceeds, pid))
            if shares == h["shares"]:
                c.execute("DELETE FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol))
            else:
                c.execute("UPDATE holdings SET shares=shares-?, cost_p=cost_p-?, fee_p=? WHERE profile_id=? AND symbol=?",
                          (shares, cost_part, held_fee - buy_fee, pid, symbol))
            if source != "MANUAL":
                until = (now_pkt() + timedelta(days=db.get_setting("cooldown_days"))).date().isoformat()
                loss_days = int(db.get_setting("loss_cooldown_days") or 0)
                if realized < 0 and loss_days > 0:                    # a loser is not bought straight back: wait this many trading days
                    until = max(until, add_trading_days(now_pkt().date(), loss_days).isoformat())
                c.execute("INSERT INTO cooldowns(profile_id,symbol,until) VALUES(?,?,?) "
                          "ON CONFLICT(profile_id,symbol) DO UPDATE SET until=excluded.until", (pid, symbol, until))
        cur = c.execute(
            "INSERT INTO trades(profile_id,epoch,ts,symbol,side,shares,price_p,fee_p,source,reason,realized_p,charges_json,buy_fee_p,buy_fee_est,"
            "archetype,regime,hold_days,entry_ts,horizon,exit_kind) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (pid, p["epoch"], now_s, symbol, side, shares, price, fee, source, reason, realized,
                                                                json.dumps(ch["items"]), buy_fee, buy_est, tr_arch, tr_reg, tr_hold, tr_entry, tr_hz, tr_exit))
        tid = cur.lastrowid
        ledger.add_trade(c, pid, p["epoch"], side, symbol, shares, price, gross, fee, p["cash_p"], tid, source, now_s)
    if side == "SELL":
        try:
            from . import auto_learner, gemini_trader
            auto_learner.recalculate(pid)
            tr_row = db.row("SELECT * FROM trades WHERE id=?", (tid,))
            if tr_row:
                gemini_trader.record_closed_trade(pid, tr_row, prev_owner=prev_owner)
        except Exception:
            pass
    if source == "MANUAL":                    # a buy or sell made by hand (dashboard or phone): the phone feed and push tell the profile's other devices
        db.log_event(pid, "notice", f"{'Bought' if side == 'BUY' else 'Sold'} {shares:,} {symbol} @ PKR {pkr(price):,.2f}", {"trade_ids": [tid]})
    return {"id": tid, "symbol": symbol, "side": side, "shares": shares, "price": pkr(price), "fee": pkr(fee),
            "charges": [{"label": i["label"], "amount": pkr(i["p"])} for i in ch["items"]],
            "realized": pkr(realized), "source": source, "archetype": tr_arch, "regime": tr_reg}


def _held_fee(h):
    """Buy-side charges inside a holding's cost. Holdings bought before charges were itemised have none recorded: estimate them."""
    if h["fee_p"] is not None:
        return int(h["fee_p"])
    cost = h["cost_p"]
    return int(round(cost - cost / (1 + charges.all_in_rate())))


def owners(pid):
    """symbol -> 'manual' | 'asad' | 'auto': who opened each open position (a hand-bought position stays 'manual')."""
    out = {}
    for h in db.rows("SELECT symbol, manual_lock, opened FROM holdings WHERE profile_id=?", (pid,)):
        if h["manual_lock"]:
            out[h["symbol"]] = "manual"
            continue
        # the buy that opened the position has exactly the `opened` timestamp; the newest one wins if an earlier,
        # closed position was bought in the same second
        r = (db.row("SELECT source FROM trades WHERE profile_id=? AND symbol=? AND side='BUY' AND ts=? ORDER BY id DESC LIMIT 1",
                    (pid, h["symbol"], h["opened"] or ""))
             or db.row("SELECT source FROM trades WHERE profile_id=? AND symbol=? AND side='BUY' AND ts>=? ORDER BY id LIMIT 1",
                       (pid, h["symbol"], h["opened"] or "")))
        src = r["source"] if r else ""
        out[h["symbol"]] = "asad" if src == "ASAD" else ("gemini" if src == "GEMINI" else "auto")
    return out


def add_trading_days(start, n):
    """The date n trading days after `start` (a date): Saturdays, Sundays and the holidays in Settings do not count."""
    holidays = set(db.get_setting("holidays") or [])
    d, left = start, int(n)
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in holidays:
            left -= 1
    return d


def in_cooldown(pid, symbol):
    r = db.row("SELECT until FROM cooldowns WHERE profile_id=? AND symbol=?", (pid, symbol))
    return bool(r and r["until"] >= now_pkt().date().isoformat())


# ---------------- watchlist ----------------
def watch(pid, symbol, on=True):
    symbol = safe_symbol(symbol)
    get_profile(pid)
    with db.tx() as c:
        if on:
            if not c.execute("SELECT 1 FROM companies WHERE symbol=?", (symbol,)).fetchone():
                raise OrderError(f"{symbol} is not in the discovered universe")
            c.execute("INSERT OR IGNORE INTO watchlist(profile_id,symbol) VALUES(?,?)", (pid, symbol))
        else:
            c.execute("DELETE FROM watchlist WHERE profile_id=? AND symbol=?", (pid, symbol))


def watchlist(pid):
    return [r["symbol"] for r in db.rows("SELECT symbol FROM watchlist WHERE profile_id=? ORDER BY symbol", (pid,))]


# ---------------- portfolio & scorecard ----------------
def _levels(h, price):
    """The exit plan saved with a position and where the price stands against it (all PKR, None when not set).

    stop is the stop that applies NOW: for a trailing plan the larger of the saved stop and (highest price since the buy minus the trail).
    exit_status / exit_label: Hold - Trend Intact | Hold - Trend Weak | Near Target | Target Reached | Stop Triggered (None without a plan).
    A position bought before horizons existed has no plan: horizon_suggested says which one the engine would give it today."""
    from . import horizon
    stop, target = horizon.effective_stop(h), pkr(h["target_p"]) if h.get("target_p") else None
    state = None
    px = pkr(price) if price else None
    if stop or target:
        state = "stop_hit" if stop and px and px <= stop else "target_hit" if target and px and px >= target else "active"
    status, label = (None, None)
    if stop or target:
        status, label = horizon.exit_status(h, px, horizon.trend_ok(h["symbol"], h.get("horizon")))
    sug = None
    if not h.get("horizon"):
        try:
            sug = horizon.cached(h["symbol"])["horizon"]
        except Exception:
            sug = None
    hz = h.get("horizon")
    return {"stop": stop, "target": target, "stop_saved": pkr(h["stop_p"]) if h.get("stop_p") else None,
            "stop_pct": round((stop / px - 1) * 100, 1) if stop and px else None,                # negative: how far below the price now
            "target_pct": round((target / px - 1) * 100, 1) if target and px else None,          # positive: how far above the price now
            "loss_at_stop": pkr(h["cost_p"] - h["shares"] * to_p(stop)) if stop else None,       # what is lost against cost if the stop is reached (before the sell charges)
            "gain_at_target": pkr(h["shares"] * to_p(target) - h["cost_p"]) if target else None,
            "levels_state": state, "horizon": hz, "horizon_label": horizon.HORIZONS[hz]["label"] if hz in horizon.HORIZONS else None,
            "trail_pct": h.get("trail_pct"), "peak": pkr(h["peak_p"]) if h.get("peak_p") else None,
            "stage2": bool(h.get("target_hit")),
            "exit_status": status, "exit_label": label, "horizon_suggested": sug,
            "horizon_suggested_label": horizon.HORIZONS[sug]["label"] if sug in horizon.HORIZONS else None}


def set_plan(pid, symbol, horizon_key=None, cfg=None):
    """Give an open position the exit plan of a horizon (default: the one the engine picks), worked out from its average cost.
    Replaces any plan it has. Returns the plan."""
    from . import horizon
    symbol = safe_symbol(symbol)
    h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol))
    if not h:
        raise OrderError(f"You do not hold {symbol}")
    comp = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if horizon_key is None:
        horizon_key = horizon.classify(symbol, comp=comp, cfg=cfg)["horizon"]
    if horizon_key not in horizon.HORIZONS:
        raise OrderError("Horizon must be short, medium or long")
    entry = pkr(h["cost_p"]) / h["shares"]
    atr = (horizon.classify(symbol, comp=comp)["tech"] or {}).get("atr")
    pl = horizon.plan(horizon_key, entry, atr, cfg)
    peak = max(h["peak_p"] or 0, comp["price_p"] or 0, int(round(entry * 100)))
    with db.tx() as c:
        c.execute("UPDATE holdings SET stop_p=?, target_p=?, horizon=?, trail_pct=?, peak_p=?, stop_hit=0, target_hit=0 WHERE profile_id=? AND symbol=?",
                  (to_p(pl["stop"]), to_p(pl["target"]), horizon_key, pl["trail_pct"], peak, pid, symbol))
    db.log_event(pid, "user", f"{symbol}: exit plan set ({pl['label']}): {pl['text']}")
    return pl


def portfolio(pid):
    p = get_profile(pid)
    holds = db.rows("SELECT h.*, c.price_p, c.change_pct, c.name, c.shariah FROM holdings h "
                    "LEFT JOIN companies c ON c.symbol=h.symbol WHERE h.profile_id=? ORDER BY h.symbol", (pid,))
    out, invested, mkt = [], 0, 0
    own = owners(pid)
    win_pl = win_cost = loss_pl = loss_cost = 0
    for h in holds:
        price = h["price_p"] or 0
        value = h["shares"] * price
        pl = value - h["cost_p"]
        invested += h["cost_p"]
        mkt += value
        if pl > 0:
            win_pl += pl
            win_cost += h["cost_p"]
        elif pl < 0:
            loss_pl += pl
            loss_cost += h["cost_p"]
        sig = signals.best(h["symbol"]) or {}
        out.append({
            "symbol": h["symbol"], "name": h["name"], "shares": h["shares"], "avg_cost": pkr(h["cost_p"] / h["shares"]),
            "cost": pkr(h["cost_p"]), "price": pkr(price), "value": pkr(value), "pl": pkr(pl),
            "pl_pct": round(pl / h["cost_p"] * 100, 2) if h["cost_p"] else 0.0,
            "verdict": sig.get("verdict"), "signal_source": sig.get("source"), "rsi": sig.get("rsi"),
            "macd": sig.get("macd"), "ma_buy": sig.get("ma_buy"), "ma_sell": sig.get("ma_sell"),
            "signal_ts": sig.get("ts"), "manual_lock": bool(h["manual_lock"]), "owner": own.get(h["symbol"], "auto"), "change_pct": h["change_pct"],
            "shariah": h["shariah"], **_levels(h, price),
        })
    realized = db.row("SELECT COALESCE(SUM(realized_p),0) AS r, COALESCE(SUM(fee_p),0) AS f FROM trades "
                      "WHERE profile_id=? AND epoch=?", (pid, p["epoch"]))
    equity = p["cash_p"] + mkt
    return {
        "profile": {k: p[k] for k in ("id", "name", "paused", "autopilot_on", "shariah_only", "epoch")},
        "holdings": out,
        "scorecard": {
            "total_invested": pkr(invested), "available_cash": pkr(p["cash_p"]),
            "market_value": pkr(mkt), "equity": pkr(equity), "start_cash": pkr(p["start_cash_p"]),
            "total_profit": pkr(win_pl), "total_profit_pct": round(win_pl / win_cost * 100, 2) if win_cost else 0.0,
            "total_loss": pkr(-loss_pl), "total_loss_pct": round(-loss_pl / loss_cost * 100, 2) if loss_cost else 0.0,
            "net_unrealized": pkr(win_pl + loss_pl),
            "net_unrealized_pct": round((win_pl + loss_pl) / invested * 100, 2) if invested else 0.0,
            "realized": pkr(realized["r"]), "fees": pkr(realized["f"]),
            "overall_pl": pkr(equity - p["start_cash_p"]),
            "overall_pl_pct": round((equity - p["start_cash_p"]) / p["start_cash_p"] * 100, 2),
        },
    }


def realized_report(pid, date=None):
    """Profit actually locked in by sales on one day (Pakistan date, default today), after every charge.

    For each sale: net = what was received after the sell charges - what the shares cost including their buy charges. This is the same number
    stored as realized_p. "Before charges" adds both sets of charges back, so you can see what the trade made and what the charges took.
    Sales of shares bought before charges were itemised have estimated buy charges (marked)."""
    p = get_profile(pid)
    date = date or now_pkt().date().isoformat()
    try:
        if len(date) != 10 or date != _date.fromisoformat(date).isoformat():
            raise ValueError
    except ValueError:
        raise ValueError("date must look like 2026-12-02")
    rows = db.rows("SELECT * FROM trades WHERE profile_id=? AND epoch=? AND substr(ts,1,10)=? ORDER BY id", (pid, p["epoch"], date))
    sells, paid, by_label = [], 0, {}
    est_rate = charges.all_in_rate()
    for t in rows:
        paid += t["fee_p"]
        items = json.loads(t["charges_json"]) if t["charges_json"] else []
        for i in items:
            by_label[i["label"]] = by_label.get(i["label"], 0) + i["p"]
        if not items and t["fee_p"]:
            by_label["Charges (older trade, not itemised)"] = by_label.get("Charges (older trade, not itemised)", 0) + t["fee_p"]
        if t["side"] != "SELL":
            continue
        gross = t["shares"] * t["price_p"]
        cost_part = gross - t["fee_p"] - t["realized_p"]                      # what the sold shares cost, buy charges included
        estimated = t["buy_fee_p"] is None or bool(t["buy_fee_est"])
        buy_fee = int(round(cost_part - cost_part / (1 + est_rate))) if t["buy_fee_p"] is None else t["buy_fee_p"]
        before = t["realized_p"] + t["fee_p"] + buy_fee
        sells.append({
            "time": t["ts"][11:16], "symbol": t["symbol"], "shares": t["shares"], "source": t["source"],
            "buy_avg": pkr((cost_part - buy_fee) / t["shares"]), "sell_price": pkr(t["price_p"]),
            "before_charges": pkr(before), "buy_charges": pkr(buy_fee), "sell_charges": pkr(t["fee_p"]),
            "charges": pkr(buy_fee + t["fee_p"]), "net": pkr(t["realized_p"]),
            "net_pct": round(t["realized_p"] / cost_part * 100, 2) if cost_part else 0.0, "estimated": estimated,
            "sell_charge_items": [{"label": i["label"], "amount": pkr(i["p"])} for i in items], "reason": t["reason"],
            "_b": before, "_c": buy_fee + t["fee_p"], "_n": t["realized_p"]})
    wins = [s for s in sells if s["_n"] > 0]
    losses = [s for s in sells if s["_n"] < 0]
    out = {
        "date": date, "profile_id": pid, "sells": len(sells), "buys": sum(1 for t in rows if t["side"] == "BUY"),
        "net_realized": pkr(sum(s["_n"] for s in sells)), "before_charges": pkr(sum(s["_b"] for s in sells)),
        "charges_on_sold": pkr(sum(s["_c"] for s in sells)), "wins": len(wins), "losses": len(losses),
        "charges_paid_today": pkr(paid), "charge_items": [{"label": k, "amount": pkr(v)} for k, v in sorted(by_label.items(), key=lambda x: -x[1])],
        "trades": sells[::-1],
        "schedule": {"as_of": charges.SCHEDULE["as_of"], "url": charges.SCHEDULE["url"]},
        "note": ("Net = what you received after the sell charges minus what the shares cost, buy charges included. "
                 "Charges follow the PSX Schedule of Charges plus your broker commission and sales tax (Settings). Capital gains tax is not included."),
    }
    for s in out["trades"]:
        for k in ("_b", "_c", "_n"):
            s.pop(k, None)
    return out


def trade_history(pid, all_epochs=False, limit=500):
    p = get_profile(pid)
    q = "SELECT * FROM trades WHERE profile_id=?" + ("" if all_epochs else " AND epoch=?") + " ORDER BY id DESC LIMIT ?"
    args = (pid, limit) if all_epochs else (pid, p["epoch"], limit)
    return [{**t, "price": pkr(t["price_p"]), "fee": pkr(t["fee_p"]), "realized": pkr(t["realized_p"])}
            for t in db.rows(q, args)]
