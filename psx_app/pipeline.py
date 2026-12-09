"""The unified automated pipeline: Scanner -> Asad backtest validation -> Auto-trader with horizon exits.

  1. Scanner     scanner._candidates ranks the stocks (PSX prices and indicators, the Investing.com verdict, NCCPL sector flow behind the horizon), after the
                 liquidity floor (minimum daily turnover in PKR), the risk limits and the usual filters (Shariah, circuit, cooldown, chasing, sector count).
  2. Validation  Asad (the PyBroker back-test) must say BUY with a track record score above the minimum. Without the engine installed the stock is
                 bought without this step and the Timeline says so.
  3. Auto-trader the buy is sized inside the budget and the portfolio caps (at most 20% of the budget in High Risk stocks, at most 25% in one sector),
                 saved with its horizon plan (target, stop-loss, trailing stop), and from then on `exits()` sells it when the plan says so.

Auto-buy and Asad's own budget both buy through `buy()`, and the autopilot cycle runs `exits()` before it looks for anything new, so one cycle is one
sequence: exits -> scan -> validate -> buy. Simulated money; none of this is investment advice.
"""
import logging
from . import agents, charges, db, horizon, nccpl, signals, trading
from .util import pkr, to_p, age_minutes, iso

log = logging.getLogger("psx.pipeline")
STALE_QUOTE_MIN = 20
DEFAULT_HIGH_RISK_PCT, DEFAULT_SECTOR_PCT = 20.0, 25.0
SHARP_NEG_FLOW_PKR = -100_000_000.0         # PKR -100M 5-day institutional net outflow triggers Stage 2 exit
SHARP_NEG_FLOW_MIN_PKR = -10_000_000.0      # or PKR -10M+ when sector flow score drops to <= 20/100


# ---------------------------------------------------------------- per-position metadata (schema-compatible via kv)
def _pmk(pid, sym):
    return f"pos_meta:{pid}:{sym.upper()}"


def get_pos_meta(pid, sym, opened=None):
    v = db.get_kv(_pmk(pid, sym))
    if not isinstance(v, dict):
        return None
    if opened is not None and v.get("opened") != opened:
        return None
    return v


def set_pos_meta(pid, sym, meta):
    db.set_kv(_pmk(pid, sym), meta)


def clear_pos_meta(pid, sym):
    with db.tx() as c:
        c.execute("DELETE FROM kv WHERE key=?", (_pmk(pid, sym),))


def drop_stale_pos_meta(pid, held_opened):
    prefix = f"pos_meta:{pid}:"
    with db.tx() as c:
        for r in c.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall():
            sym = r["key"][len(prefix):]
            if sym not in held_opened:
                c.execute("DELETE FROM kv WHERE key=?", (r["key"],))


def is_sharp_negative_flow(raw_sector, flows_5d=None):
    """True + plain-English reason when 5-day NCCPL institutional flow for a sector turned sharply negative."""
    fl = flows_5d if flows_5d is not None else nccpl.sector_flows(5)
    if not fl or not fl.get("available"):
        return False, ""
    code, sec_name = nccpl.sector_for(raw_sector)
    secs = fl.get("sectors") or {}
    sec = secs.get(code)
    if not sec:
        return False, ""
    inst = float(sec.get("inst") or 0.0)
    if inst >= 0:
        return False, ""
    maxabs = max((abs(float(s.get("inst") or 0.0)) for s in secs.values()), default=0.0)
    flow_pts = (50.0 + 50.0 * inst / maxabs) if maxabs > 0 else 50.0
    if inst <= SHARP_NEG_FLOW_PKR or (inst <= SHARP_NEG_FLOW_MIN_PKR and flow_pts <= 20.0):
        return True, f"NCCPL 5-day institutional flow in {sec_name} turned sharply negative (-PKR {abs(inst) / 1e6:,.1f}M)"
    return False, ""


# ---------------------------------------------------------------- stage 2: validation
def validator(cfg):
    """(agent id, note). The agent that must agree before a buy: the one chosen in the Auto-buy settings, else Asad's engine when validation is on.
    (None, note) means no validation will happen, and the note says why."""
    if cfg.get("agent"):
        return cfg["agent"], ""
    if not cfg.get("validate", True):
        return None, "Backtest validation is switched off"
    from . import asad
    ok, reason = asad.available()
    if not ok:
        return None, f"Asad's back-test is not available ({reason}), so stocks were bought without it"
    return asad.ENGINE, ""


# ---------------------------------------------------------------- stage 3: caps and the plan
def managed_budget(pid):
    """What the robots may have invested together: Auto-buy + Asad + Gemini AI budgets, each only when switched on."""
    from . import asad, gemini_trader, scanner
    a, s, g = scanner.get_cfg(pid), asad.get_cfg(pid), gemini_trader.get_cfg(pid)
    return (a["budget"] if a["on"] else 0.0) + (s["budget"] if s["on"] else 0.0) + (g["budget"] if g["on"] else 0.0)


def cap_base(pid, own_budget):
    """The budget the caps are shares of: everything the robots may invest together (their positions all count towards the caps)."""
    return max(managed_budget(pid), own_budget)


def exposure(pid):
    """Cost (PKR) of the positions the robots manage: in High Risk stocks and per sector. Hand-bought positions are not counted."""
    own = trading.owners(pid)
    out = {"high": 0.0, "sectors": {}, "total": 0.0, "tiers": {"SAFE": 0.0, "MEDIUM": 0.0, "HIGH": 0.0}}
    for h in db.rows("SELECT h.symbol, h.cost_p, c.tier, c.sector FROM holdings h LEFT JOIN companies c ON c.symbol=h.symbol WHERE h.profile_id=?", (pid,)):
        if own.get(h["symbol"], "auto") == "manual":
            continue
        cost = pkr(h["cost_p"])
        out["total"] += cost
        if h["tier"] in out["tiers"]:
            out["tiers"][h["tier"]] += cost
        if h["tier"] == "HIGH":
            out["high"] += cost
        if h["sector"]:
            out["sectors"][h["sector"]] = out["sectors"].get(h["sector"], 0.0) + cost
    return out


def fit_spend(pid, comp, spend, budget, cfg, exp=None):
    """(spend allowed, note) after the two portfolio caps. The caps are shares of `budget`; 0 switches a cap off. A stock with no known sector is
    not held to the sector cap (there is nothing to compare). The money already in the same group is counted before this buy."""
    exp = exp or exposure(pid)
    fee = 1 + charges.all_in_rate()
    note = ""
    hi = cfg.get("max_high_risk_pct", DEFAULT_HIGH_RISK_PCT)
    if hi and budget and comp.get("tier") == "HIGH":
        room = budget * hi / 100.0 - exp["high"]
        if room < spend * fee:
            spend, note = max(room / fee, 0.0), f"High Risk cap: at most {hi:g}% of the budget (PKR {budget * hi / 100:,.0f}) may be in High Risk stocks"
    sec = cfg.get("max_sector_pct", DEFAULT_SECTOR_PCT)
    if sec and budget and comp.get("sector"):
        room = budget * sec / 100.0 - exp["sectors"].get(comp["sector"], 0.0)
        if room < spend * fee:
            spend, note = max(room / fee, 0.0), f"Sector cap: at most {sec:g}% of the budget (PKR {budget * sec / 100:,.0f}) may be in one sector"
    return spend, note


def bought(exp, comp, cost):
    """Add a finished buy to an exposure() result so the next pick of the same pass sees it."""
    exp["total"] += cost
    if comp.get("tier") in exp.get("tiers", {}):
        exp["tiers"][comp["tier"]] += cost
    if comp.get("tier") == "HIGH":
        exp["high"] += cost
    if comp.get("sector"):
        exp["sectors"][comp["sector"]] = exp["sectors"].get(comp["sector"], 0.0) + cost


def allowed_horizons(cfg):
    got = cfg.get("horizons")
    return [h for h in horizon.HORIZONS if h in (got if isinstance(got, (list, tuple)) else horizon.HORIZONS)]


def buy(pid, sym, comp, shares, source, why, cfg=None, hz=None, archetype="", regime=""):
    """Place the buy with its horizon plan, strategy archetype, and market regime tag saved. Returns (trade, plan)."""
    from . import auto_learner
    hz = hz or horizon.classify(sym, comp=comp, cfg=cfg)
    price = pkr(comp["price_p"])
    pl = horizon.plan(hz["horizon"], price, (hz.get("tech") or {}).get("atr"), cfg)
    stop_p, target_p = to_p(pl["stop"]), to_p(pl["target"])
    if not 0 < stop_p < comp["price_p"]:
        stop_p = max(int(comp["price_p"] * 0.97), 1)
    if target_p <= comp["price_p"]:
        target_p = comp["price_p"] + 1
    arch = archetype or auto_learner.classify_archetype(sym, comp=comp, hz=hz)
    reg = regime or auto_learner.regime_tag()
    t = trading.place_order(pid, sym, "BUY", shares, source, why + f" | {pl['label']} plan: target {pl['target_pct']:g}%, "
                            + (f"trailing stop {pl['trail_pct']:g}%" if pl["trail_pct"] else f"stop {pl['stop_pct']:g}%")
                            + (f" | {arch}" if arch else ""),
                            stop_p=stop_p, target_p=target_p, horizon=hz["horizon"], trail_pct=pl["trail_pct"],
                            archetype=arch, regime=reg)
    return t, pl


# ---------------------------------------------------------------- pyramiding (scale into winners)
def pyramid_addons(pid, p, cfg, note):
    """When Pyramiding is enabled and a Stage-1 (50%) entry rises >= +2.5% with intact BUY/STRONG BUY verdict,
    automatically add the remaining 50% tranche and raise stop-loss to entry breakeven."""
    out = {"trade_ids": [], "actions": [], "added": []}
    if not cfg.get("pyramiding"):
        return out
    fee_mult = 1 + charges.all_in_rate()
    rows = db.rows("SELECT h.*, c.price_p px, c.quote_updated qu, c.change_pct FROM holdings h "
                   "JOIN companies c ON c.symbol=h.symbol WHERE h.profile_id=?", (pid,))
    for h in rows:
        sym = h["symbol"]
        if h.get("target_hit"):
            continue                                        # already took Stage 1 profit; do not pyramid after target
        if h["manual_lock"] and not p.get("manage_manual"):
            continue
        meta = get_pos_meta(pid, sym, h["opened"])
        if not meta or not meta.get("pyramid_enabled") or meta.get("pyramid_stage") != 1:
            continue
        age = age_minutes(h["qu"])
        if not h["px"] or age is None or age > STALE_QUOTE_MIN:
            continue
        init_p = int(meta.get("initial_entry_p") or (h["cost_p"] // max(h["shares"], 1)))
        if init_p <= 0:
            continue
        cur_p = int(h["px"])
        gain_pct = (cur_p - init_p) / init_p * 100.0
        trigger = float(meta.get("trigger_pct") or cfg.get("pyramid_trigger_pct") or 2.5)
        if gain_pct < trigger:
            continue
        if h["target_p"] and cur_p >= h["target_p"]:
            continue                                        # price already reached horizon target
        sig = signals.get_signal(sym)
        verdict = (sig or {}).get("verdict")
        if verdict not in ("BUY", "STRONG BUY") or not (sig or {}).get("reliable", 1):
            note(f"{sym}: up {gain_pct:+.2f}% for pyramid add-on, but verdict is {verdict or 'unavailable'} (need BUY / STRONG BUY)", "skip")
            continue
        cash_p = trading.get_profile(pid)["cash_p"]
        want_shares = int(meta.get("addon_shares") or h["shares"])
        add_shares = min(want_shares, charges.fit_shares(want_shares, cur_p, cash_p))
        if add_shares < 1:
            note(f"{sym}: up {gain_pct:+.2f}% for pyramid add-on, but not enough cash for the remaining tranche", "warn")
            continue
        # Raise stop-loss to entry breakeven (strictly below current fill price so place_order accepts it)
        est_add_cost = int(round(add_shares * cur_p * fee_mult))
        blended_entry_p = int(round((h["cost_p"] + est_add_cost) / (h["shares"] + add_shares)))
        breakeven_p = max(int(h["stop_p"] or 0), min(blended_entry_p, cur_p - 1))
        breakeven_p = max(1, min(breakeven_p, cur_p - 1))
        why = (f"PYRAMID ADD-ON (2/2): +{gain_pct:.2f}% from initial entry with {verdict}; "
               f"added remaining 50% tranche ({add_shares} sh) and raised stop-loss to entry breakeven PKR {pkr(breakeven_p):,.2f}")
        try:
            t = trading.place_order(pid, sym, "BUY", add_shares, "AUTOPILOT", why,
                                    stop_p=breakeven_p, target_p=h["target_p"],
                                    horizon=h["horizon"], trail_pct=h["trail_pct"])
            meta = dict(meta, pyramid_stage=2, addon_price_p=cur_p, addon_shares_filled=add_shares,
                        breakeven_stop_p=breakeven_p, addon_at=iso())
            set_pos_meta(pid, sym, meta)
            out["trade_ids"].append(t["id"])
            out["actions"].append(f"PYRAMID BOUGHT {t['shares']} {sym} @ {t['price']:,.2f} (+{gain_pct:.2f}%, stop -> breakeven PKR {pkr(breakeven_p):,.2f})")
            out["added"].append({"symbol": sym, "shares": t["shares"], "price": t["price"], "gain_pct": round(gain_pct, 2),
                                 "breakeven_stop": pkr(breakeven_p)})
            note(f"Pyramid add-on {sym}: bought {t['shares']} sh @ PKR {t['price']:,.2f} (+{gain_pct:.2f}%, {verdict}); stop-loss raised to breakeven PKR {pkr(breakeven_p):,.2f}", "buy")
        except trading.OrderError as e:
            note(f"{sym}: pyramid add-on blocked ({e})", "warn")
    return out


# ---------------------------------------------------------------- exits (Two-Stage Asymmetric Exit)
def exits(pid, p, auto_sell, sell, note, cfg=None):
    """Two-Stage Asymmetric Exit for every horizon-planned position:
      - Stage 1 (Lock Profit): at Horizon Target (+6% Short / +15% Medium / +25% Long), sell 50% of shares to bank
        realized profit and move stop-loss on the remaining 50% to Entry Price (risk-free) with a dynamic trailing stop
        (2.5% Short, 5% Medium, 8% Long). (If Partial Take-Profit is switched off for that horizon, sells 100%.)
      - Stage 2 (Let Winners Run): trail the remaining 50% using the dynamic trailing stop below peak price, or exit
        immediately if Verdict flips to STRONG SELL or NCCPL institutional sector flow turns sharply negative.
    Returns the number of sales."""
    from . import auto_learner, scanner
    cfg = cfg if cfg is not None else scanner.get_cfg(pid)
    flows_5d = nccpl.sector_flows(5)
    n = 0
    for h in db.rows("SELECT h.*, c.price_p px, c.quote_updated qu, c.sector FROM holdings h JOIN companies c ON c.symbol=h.symbol "
                     "WHERE h.profile_id=? AND h.horizon IS NOT NULL", (pid,)):
        age = age_minutes(h["qu"])
        if not h["px"] or age is None or age > STALE_QUOTE_MIN:
            continue
        hz_key = h["horizon"]
        lab = horizon.HORIZONS[hz_key]["label"]
        price = pkr(h["px"])
        stop, target = horizon.effective_stop(h), pkr(h["target_p"]) if h["target_p"] else None
        stage2 = bool(h.get("target_hit"))
        partial_on = bool(cfg.get(f"hz_{hz_key}_partial", True))

        # Net P&L % against cost (after buy fee + estimated sell fee) for Time-Stop check
        sell_fee_est = charges.total("SELL", h["shares"], int(h["px"]))
        net_pl_pct = ((h["shares"] * int(h["px"]) - sell_fee_est) - int(h["cost_p"])) / int(h["cost_p"]) * 100.0 if h["cost_p"] else 0.0
        hold_days = auto_learner.trading_days_held(h.get("opened"))

        why, sell_shares, enter_stage2 = None, h["shares"], False
        if stop and price <= stop:
            if h["trail_pct"] and h["peak_p"] and stop > pkr(h["stop_p"] or 0):
                why = (f"{lab} stop reached: PKR {price:,.2f} is at or under the trailing stop of PKR {stop:,.2f} "
                       f"({h['trail_pct']:g}% below the high of PKR {pkr(h['peak_p']):,.2f})"
                       + (" (Stage 2 runner exit)" if stage2 else ""))
            elif stage2:
                why = f"{lab} stop reached: PKR {price:,.2f} hit risk-free breakeven stop of PKR {stop:,.2f} (Stage 2 exit)"
            else:
                why = f"{lab} stop reached: PKR {price:,.2f} is at or under the stop of PKR {stop:,.2f}"
        elif (hz_key == "short" and not stage2 and hold_days >= auto_learner.TIME_STOP_DAYS
              and -auto_learner.TIME_STOP_BAND_PCT <= net_pl_pct <= auto_learner.TIME_STOP_BAND_PCT):
            why = (f"Short-Term Time-Stop (Dead Money): held {hold_days} trading days with net P&L {net_pl_pct:+.2f}% "
                   f"(within -{auto_learner.TIME_STOP_BAND_PCT:g}% to +{auto_learner.TIME_STOP_BAND_PCT:g}%) — exiting to recycle capital")
        elif stage2:
            sig = signals.best(h["symbol"])
            if sig and sig.get("verdict") == "STRONG SELL" and sig.get("reliable", 1):
                why = f"{lab} Stage 2 exit: Verdict flipped to STRONG SELL ({sig.get('source')}) while trailing remaining 50%"
            else:
                neg_flow, neg_why = is_sharp_negative_flow(h.get("sector"), flows_5d)
                if neg_flow:
                    why = f"{lab} Stage 2 exit: {neg_why}"
        elif target and price >= target:
            if partial_on and h["shares"] >= 2:
                sell_shares = max(1, h["shares"] // 2)
                entry_p = max(1, int(round(h["cost_p"] / h["shares"])))
                trail_pct = horizon.stage2_trail_pct(hz_key, cfg)
                why = (f"{lab} target reached (Stage 1 partial take-profit: sold 50% [{sell_shares}/{h['shares']} sh], "
                       f"stop moved to breakeven PKR {pkr(entry_p):,.2f}, Stage 2 trail {trail_pct:g}%): "
                       f"PKR {price:,.2f} is at or over PKR {target:,.2f}")
                enter_stage2 = True
            else:
                why = f"{lab} target reached: PKR {price:,.2f} is at or over PKR {target:,.2f}"
        if not why:
            # Adaptive Breakeven + 1.5*ATR(14) Trail once unrealized gain hits +3.0%
            if not (h["manual_lock"] and not p["manage_manual"]) and not h.get("be_locked") and h["shares"] > 0:
                held_fee = trading._held_fee(h)
                entry_p = max(1, int(round((int(h["cost_p"]) - held_fee) / h["shares"])))
                gain_pct = (int(h["px"]) - entry_p) / entry_p * 100.0
                if gain_pct >= auto_learner.BE_TRIGGER_PCT:
                    be_stop_p = min(int(h["px"]) - 1, int(round(entry_p * auto_learner.BE_BUFFER_MULT)))
                    atr_tr = auto_learner.atr_trail_pct(h["symbol"], fallback=h.get("trail_pct") or horizon.stage2_trail_pct(hz_key, cfg))
                    with db.tx() as c:
                        c.execute(
                            "UPDATE holdings SET stop_p=MAX(COALESCE(stop_p,0),?), trail_pct=?, peak_p=MAX(COALESCE(peak_p,0),?), be_locked=1 "
                            "WHERE profile_id=? AND symbol=?",
                            (be_stop_p, atr_tr, int(h["px"]), pid, h["symbol"]),
                        )
                    note(f"{h['symbol']}: +{gain_pct:.2f}% gain reached — stop moved to fee-covered breakeven PKR {pkr(be_stop_p):,.2f} "
                         f"(Entry x 1.005) with 1.5x ATR(14) trail ({atr_tr:g}%)", "ok")
            continue
        if h["manual_lock"] and not p["manage_manual"]:
            continue                                              # a hand-bought position: the stop/target alert tells you, you decide
        if not auto_sell:
            note(f"{h['symbol']}: {why}. Auto-sell is OFF so nothing was sold - your decision", "warn")
            continue
        try:
            sell({"symbol": h["symbol"], "shares": sell_shares}, why, "AUTOPILOT")
            if enter_stage2:
                entry_p = max(1, int(round(h["cost_p"] / h["shares"])))
                trail_pct = horizon.stage2_trail_pct(hz_key, cfg)
                with db.tx() as c:
                    c.execute(
                        "UPDATE holdings SET target_hit=1, stop_p=MAX(COALESCE(stop_p,0),?), trail_pct=?, "
                        "peak_p=MAX(COALESCE(peak_p,0),?) WHERE profile_id=? AND symbol=?",
                        (entry_p, trail_pct, h["px"], pid, h["symbol"]),
                    )
            else:
                clear_pos_meta(pid, h["symbol"])
            n += 1
        except trading.OrderError as e:
            note(f"{h['symbol']}: horizon exit blocked ({e})", "warn")
    return n


# ---------------------------------------------------------------- what the page shows about the pipeline
def status(pid):
    from . import asad, scanner
    cfg = scanner.get_cfg(pid)
    agent, why = validator(cfg)
    exp = exposure(pid)
    budget = managed_budget(pid)
    last = db.get_kv(f"scan_last:{pid}", None) or {}
    return {"stages": [
        {"id": "scanner", "label": "Scanner (PSX + NCCPL)", "on": bool(cfg["on"]),
         "detail": f"Minimum daily turnover PKR {cfg['min_turnover']:,.0f}; horizons: " + ", ".join(horizon.HORIZONS[h]["label"] for h in allowed_horizons(cfg))},
        {"id": "validation", "label": "Asad back-test validation", "on": bool(agent), "detail": ("Asad (PyBroker) must say BUY" if agent else why)},
        {"id": "trader", "label": "Auto-trader (horizon exits)", "on": bool(cfg["on"] or asad.get_cfg(pid)["on"]),
         "detail": "Targets and trailing stops are saved with every buy and checked each cycle"},
    ], "caps": {"high_risk_pct": cfg["max_high_risk_pct"], "sector_pct": cfg["max_sector_pct"], "budget": budget,
                "high_risk_used": round(exp["high"], 2), "sectors_used": {k: round(v, 2) for k, v in exp["sectors"].items()}},
        "last": {"ts": last.get("ts"), "stages": last.get("stages")}}
