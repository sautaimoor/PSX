"""Closed-loop Self-Learning Auto-Trading Engine (Contextual Bandit strategy weighting + Fee-Aware Edge + Adaptive Exits + AI Tuning Log).

1. Strategy Archetype Tracking:
   Tags every Auto-Buy position with its setup archetype (`BREAKOUT_VOL`, `PULLBACK_UPTREND`, `NCCPL_ACCUMULATION`, `VALUE_KSE30`)
   and market regime (`KSE100_BULL` vs `KSE100_BEAR`).
2. Closed-Loop Contextual Bandit Weighting:
   After every closed trade, recalculates rolling 20-trade metrics per archetype (`win_rate`, `avg_net_after_fees`, `profit_factor`, `avg_hold_days`):
     - Profit Factor >= 1.5  -> Boosted   (1.5x position size)
     - Profit Factor 1.1-1.49 -> Active   (1.0x position size)
     - Profit Factor < 1.1   -> Throttled (0.25x position size until paper-recovered)
3. Fee-Aware Expected Edge Gate:
   Requires `expected_upside_pct - round_trip_fee_pct >= 2.0%` before entering any trade.
4. Adaptive Holding & Exit Helpers:
   - Trading-day hold counter for Short-Term Time-Stop (Dead Money: >= 4 trading days with net P&L in [-1.0%, +1.0%]).
   - ATR(14) computation for Breakeven (`Entry * 1.005`) + `1.5 * ATR(14)` dynamic trailing stop once gain hits `+3.0%`.
5. One-Click Diagnostic Tuning Log (.md):
   Token-efficient Markdown report with settings, archetype learning table, last 30 closed trades, and top 10 rejected candidates.
"""
from __future__ import annotations

import statistics
from datetime import date as _date, timedelta
from . import charges, db, horizon, nccpl, xmlstore
from .util import iso, now_pkt, pkr

ARCHETYPES = ("BREAKOUT_VOL", "PULLBACK_UPTREND", "NCCPL_ACCUMULATION", "VALUE_KSE30")
ARCHETYPE_LABELS = {
    "BREAKOUT_VOL": "Breakout + High Vol",
    "PULLBACK_UPTREND": "Pullback in Uptrend",
    "NCCPL_ACCUMULATION": "NCCPL Accumulation",
    "VALUE_KSE30": "Value KSE-30 / Div-20",
}
REGIMES = ("KSE100_BULL", "KSE100_BEAR")

ROLLING_WINDOW = 20
MIN_TRADES_FOR_BANDIT = 2              # need at least 2 closed trades in an archetype before boosting/throttling
PF_BOOST = 1.5
PF_ACTIVE = 1.1
MULT_BOOST = 1.5
MULT_ACTIVE = 1.0
MULT_THROTTLE = 0.25

MIN_EXPECTED_EDGE_PCT = 2.0            # expected_upside_pct - round_trip_fee_pct >= 2.0%
TIME_STOP_DAYS = 4                     # Short-Term dead-money exit threshold (trading days)
TIME_STOP_BAND_PCT = 1.0               # net P&L between -1.0% and +1.0%
BE_TRIGGER_PCT = 3.0                   # move stop to Entry * 1.005 once unrealized gain >= +3.0%
BE_BUFFER_MULT = 1.005                 # fee-covered breakeven multiplier
ATR_PERIOD = 14
ATR_TRAIL_MULT = 1.5
ATR_TRAIL_MIN_PCT = 1.5
ATR_TRAIL_MAX_PCT = 12.0


# ---------------------------------------------------------------- classification & tagging
def regime_tag(regime=None):
    """Map scanner.market_regime() -> 'KSE100_BULL' or 'KSE100_BEAR'."""
    if regime is None:
        from . import scanner
        regime = scanner.market_regime()
    if isinstance(regime, str):
        return "KSE100_BEAR" if "bear" in regime.lower() or "down" in regime.lower() else "KSE100_BULL"
    return "KSE100_BEAR" if (regime or {}).get("regime") == "downtrend" else "KSE100_BULL"


def classify_archetype(sym, comp=None, hz=None, sig=None, rvol=None, flow=None):
    """Assign one of the 4 canonical setup archetypes for closed-loop tracking."""
    comp = comp or {}
    hz = hz or {}
    sig = sig or {}
    reasons_text = " ".join(hz.get("reasons") or []).lower()
    hz_key = hz.get("horizon")
    fund = hz.get("fundamentals") or {}
    fl = flow or hz.get("flow") or {}
    inflow_5d = float(fl.get("inflow_5d") or fl.get("inst") or 0.0)
    chg = comp.get("change_pct")

    # 1. Value KSE-30 / Div-20 (Long-Term core value setup)
    if hz_key == "long" and (comp.get("in_kse30") or comp.get("in_psxdiv20") or fund.get("strong") or hz.get("fit") == "full"):
        return "VALUE_KSE30"

    # 2. Breakout + High Vol
    if (rvol is not None and float(rvol) >= 2.0 and (chg is None or chg > 0)) or "breakout" in reasons_text:
        return "BREAKOUT_VOL"

    # 3. Pullback in Uptrend
    mb, ms = sig.get("ma_buy") or 0, sig.get("ma_sell") or 0
    if "pullback" in reasons_text or "rsi bounce" in reasons_text or (chg is not None and chg < 0 and mb > ms):
        return "PULLBACK_UPTREND"

    # 4. NCCPL Institutional Accumulation
    if inflow_5d > 0 or fl.get("fut_aligned") or hz_key == "medium":
        return "NCCPL_ACCUMULATION"

    # Fallback based on index membership / trend
    if comp.get("in_kse30") or comp.get("in_psxdiv20"):
        return "VALUE_KSE30"
    return "PULLBACK_UPTREND" if mb >= ms else "BREAKOUT_VOL"


def exit_kind_of(reason, source=""):
    """Classify a SELL trade into Target | Trail | Stop | TimeStop | Flow | Signal | Guardrail | Manual."""
    r = (reason or "").lower()
    s = (source or "").upper()
    if s == "MANUAL":
        return "Manual"
    if "time-stop" in r or "time stop" in r or "dead money" in r:
        return "TimeStop"
    if "trailing stop" in r or "atr(14)" in r or "atr trail" in r:
        return "Trail"
    if "target reached" in r or "partial take-profit" in r:
        return "Target"
    if "sharply negative" in r or "nccpl" in r:
        return "Flow"
    if "strong sell" in r:
        return "Signal"
    if s == "GUARDRAIL" or "max loss" in r or "max profit" in r or "gain protection" in r:
        return "Guardrail"
    if "stop" in r or "breakeven" in r:
        return "Stop"
    return "Signal"


# ---------------------------------------------------------------- fee-aware edge gate & ATR(14) & trading days
def round_trip_fee_pct(price_p, target_p=None, shares=100):
    """Exact PSX round-trip fee % (buy + sell charges including broker min/share, exchange fee, SECP levy, sales tax)."""
    if not price_p or price_p <= 0:
        return round(2.0 * charges.all_in_rate() * 100.0, 4)
    sh = max(int(shares or 100), 1)
    tp = int(target_p) if target_p and target_p > 0 else int(price_p)
    buy_fee = charges.total("BUY", sh, int(price_p))
    sell_fee = charges.total("SELL", sh, tp)
    gross = sh * int(price_p)
    return round((buy_fee + sell_fee) / gross * 100.0, 4) if gross > 0 else round(2.0 * charges.all_in_rate() * 100.0, 4)


def expected_edge_check(price_p, target_p, shares=100, min_edge_pct=MIN_EXPECTED_EDGE_PCT):
    """Fee-Aware Expected Edge Gate: require (expected_upside_pct - round_trip_fee_pct) >= min_edge_pct (default 2.0%).
    Returns (ok, details_dict)."""
    if not price_p or price_p <= 0 or not target_p or target_p <= price_p:
        rt = round_trip_fee_pct(price_p, target_p, shares)
        return False, {"expected_upside_pct": 0.0, "round_trip_fee_pct": rt, "net_edge_pct": round(-rt, 2),
                       "min_edge_pct": float(min_edge_pct), "reason": "target must be above entry price"}
    upside = (int(target_p) - int(price_p)) / int(price_p) * 100.0
    rt = round_trip_fee_pct(price_p, target_p, shares)
    net_edge = round(upside - rt, 2)
    ok = net_edge >= float(min_edge_pct) - 1e-9
    why = ("" if ok else
           f"Fee-Edge Gate: expected upside +{upside:.2f}% minus PSX round-trip fee {rt:.2f}% = {net_edge:+.2f}% net edge (need >= {min_edge_pct:g}%)")
    return ok, {"expected_upside_pct": round(upside, 2), "round_trip_fee_pct": round(rt, 2),
                "net_edge_pct": net_edge, "min_edge_pct": float(min_edge_pct), "reason": why}


def atr14_pct(symbol, period=ATR_PERIOD):
    """ATR(14) as % of latest close from stored OHLCV history (None if < period+1 bars)."""
    bars, _ = xmlstore.load_history(symbol)
    recent = bars[-(period + 1):]
    if len(recent) < period + 1 or not recent[-1].get("c"):
        return None
    trs = []
    for prev, b in zip(recent, recent[1:]):
        if b.get("h") and b.get("l"):
            trs.append(max(b["h"] - b["l"], abs(b["h"] - prev["c"]), abs(b["l"] - prev["c"])))
        else:
            trs.append(abs(b["c"] - prev["c"]))
    return round(statistics.fmean(trs) / recent[-1]["c"] * 100.0, 2) if trs else None


def atr_trail_pct(symbol, fallback=5.0):
    """Dynamic trailing stop distance = 1.5 * ATR(14) clamped to [1.5%, 12.0%], with clean fallback."""
    a = atr14_pct(symbol)
    if a is None or a <= 0:
        return round(float(fallback), 2)
    return round(min(max(ATR_TRAIL_MULT * a, ATR_TRAIL_MIN_PCT), ATR_TRAIL_MAX_PCT), 2)


def trading_days_held(opened_iso, as_of=None):
    """Number of PSX trading days (weekdays excluding configured holidays) elapsed between opened_iso and as_of."""
    if not opened_iso:
        return 0
    try:
        d0 = _date.fromisoformat(str(opened_iso)[:10])
    except ValueError:
        return 0
    if as_of is None:
        d1 = now_pkt().date()
    elif isinstance(as_of, str):
        d1 = _date.fromisoformat(as_of[:10])
    else:
        d1 = as_of
    if d1 <= d0:
        return 0
    holidays = set(db.get_setting("holidays") or [])
    days = 0
    cur = d0 + timedelta(days=1)
    while cur <= d1:
        if cur.weekday() < 5 and cur.isoformat() not in holidays:
            days += 1
        cur += timedelta(days=1)
    return days


# ---------------------------------------------------------------- closed-loop contextual bandit weighting
def _trade_net_pct(t):
    gross = int(t["shares"]) * int(t["price_p"])
    cost_part = gross - int(t["fee_p"] or 0) - int(t["realized_p"] or 0)
    if cost_part <= 0:
        return 0.0
    return round(int(t["realized_p"] or 0) / cost_part * 100.0, 2)


def _trade_gross_pct(t):
    gross_sell = int(t["shares"]) * int(t["price_p"])
    cost_part = gross_sell - int(t["fee_p"] or 0) - int(t["realized_p"] or 0)
    buy_fee = int(t["buy_fee_p"] or 0)
    gross_buy = cost_part - buy_fee
    if gross_buy <= 0:
        return 0.0
    return round((gross_sell - gross_buy) / gross_buy * 100.0, 2)


def _archetype_stats(rows, arch_id):
    n = len(rows)
    wins = [t for t in rows if int(t["realized_p"] or 0) > 0]
    losses = [t for t in rows if int(t["realized_p"] or 0) < 0]
    win_rate = round(len(wins) / n * 100.0, 1) if n else 0.0
    gp = sum(int(t["realized_p"] or 0) for t in wins)
    gl = sum(-int(t["realized_p"] or 0) for t in losses)
    if gl > 0:
        pf = round(gp / gl, 2)
        pf_label = f"{pf:.2f}"
    elif gp > 0:
        pf = 9.99
        pf_label = "∞"
    else:
        pf = 0.0
        pf_label = "—" if n == 0 else "0.00"
    nets = [_trade_net_pct(t) for t in rows]
    avg_net = round(sum(nets) / n, 2) if n else 0.0
    holds = [int(t["hold_days"] or 0) for t in rows]
    avg_hold = round(sum(holds) / n, 1) if n else 0.0
    win_holds = [int(t["hold_days"] or 0) for t in wins]
    opt_hold = round(sum(win_holds) / len(win_holds), 1) if win_holds else avg_hold

    if n < MIN_TRADES_FOR_BANDIT:
        mult, status = MULT_ACTIVE, "Active"
    elif pf >= PF_BOOST:
        mult, status = MULT_BOOST, "Boosted"
    elif pf >= PF_ACTIVE:
        mult, status = MULT_ACTIVE, "Active"
    else:
        mult, status = MULT_THROTTLE, "Throttled"

    return {
        "id": arch_id,
        "label": ARCHETYPE_LABELS.get(arch_id, arch_id),
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "avg_net_pct": avg_net,
        "profit_factor": pf if (gl > 0 or gp == 0) else None,
        "profit_factor_num": pf,
        "profit_factor_label": pf_label,
        "avg_hold_days": avg_hold,
        "optimal_hold_days": opt_hold,
        "multiplier": mult,
        "status": status,
        "gross_profit_pkr": pkr(gp),
        "gross_loss_pkr": pkr(gl),
    }


def recalculate(pid):
    """Recalculate rolling 20-trade metrics per archetype and persist learned capital allocation weights."""
    from . import trading
    p = trading.get_profile(pid)
    sells = db.rows(
        "SELECT * FROM trades WHERE profile_id=? AND epoch=? AND side='SELL' ORDER BY id DESC",
        (pid, p["epoch"]),
    )
    by_arch = {a: [] for a in ARCHETYPES}
    by_regime = {r: [] for r in REGIMES}
    for t in sells:
        a = (t.get("archetype") or "").upper()
        if a in by_arch and len(by_arch[a]) < ROLLING_WINDOW:
            by_arch[a].append(t)
        rg = (t.get("regime") or "").upper()
        if rg in by_regime and len(by_regime[rg]) < ROLLING_WINDOW:
            by_regime[rg].append(t)

    arch_rows = [_archetype_stats(by_arch[a], a) for a in ARCHETYPES]
    tot_mult = sum(x["multiplier"] for x in arch_rows) or 1.0
    for x in arch_rows:
        x["learned_weight_pct"] = round(x["multiplier"] / tot_mult * 100.0, 1)

    regime_rows = []
    for rg in REGIMES:
        rs = by_regime[rg]
        st = _archetype_stats(rs, rg)
        st["label"] = "KSE-100 Bull (> 20-DMA)" if rg == "KSE100_BULL" else "KSE-100 Bear (< 20-DMA)"
        regime_rows.append(st)

    # Profile-wide Efficiency KPIs (current epoch, all closed sells)
    wins_all = [t for t in sells if int(t["realized_p"] or 0) > 0]
    losses_all = [t for t in sells if int(t["realized_p"] or 0) < 0]
    gp_all = sum(int(t["realized_p"] or 0) for t in wins_all)
    gl_all = sum(-int(t["realized_p"] or 0) for t in losses_all)
    net_all = gp_all - gl_all
    fees_all = sum(int(t["fee_p"] or 0) + int(t["buy_fee_p"] or 0) for t in sells)
    n_all = len(sells)
    wr_all = round(len(wins_all) / n_all * 100.0, 1) if n_all else 0.0
    if gl_all > 0:
        pf_all = round(gp_all / gl_all, 2)
        pf_all_lbl = f"{pf_all:.2f}"
    elif gp_all > 0:
        pf_all = None
        pf_all_lbl = "∞"
    else:
        pf_all = 0.0
        pf_all_lbl = "—"
    avg_hold_win = round(sum(int(t["hold_days"] or 0) for t in wins_all) / len(wins_all), 1) if wins_all else 0.0
    avg_hold_loss = round(sum(int(t["hold_days"] or 0) for t in losses_all) / len(losses_all), 1) if losses_all else 0.0

    state = {
        "profile_id": pid,
        "profile": p["name"],
        "updated_at": iso(),
        "window": ROLLING_WINDOW,
        "kpis": {
            "net_pnl_after_fees": pkr(net_all),
            "gross_profit": pkr(gp_all),
            "gross_loss": pkr(gl_all),
            "total_fees": pkr(fees_all),
            "profit_factor": pf_all,
            "profit_factor_label": pf_all_lbl,
            "win_rate_pct": wr_all,
            "wins": len(wins_all),
            "losses": len(losses_all),
            "closed_trades": n_all,
            "avg_hold_winners": avg_hold_win,
            "avg_hold_losers": avg_hold_loss,
        },
        "archetypes": arch_rows,
        "weights": {x["id"]: x["multiplier"] for x in arch_rows},
        "regimes": regime_rows,
        "rules": {
            "min_edge_pct": MIN_EXPECTED_EDGE_PCT,
            "round_trip_fee_pct": round(2.0 * charges.all_in_rate() * 100.0, 2),
            "time_stop_days": TIME_STOP_DAYS,
            "time_stop_band_pct": TIME_STOP_BAND_PCT,
            "be_trigger_pct": BE_TRIGGER_PCT,
            "be_buffer_mult": BE_BUFFER_MULT,
            "atr_period": ATR_PERIOD,
            "atr_trail_mult": ATR_TRAIL_MULT,
        },
    }
    db.set_kv(f"learner_state:{pid}", state)
    return state


def dashboard(pid):
    """Return fresh self-learning efficiency state for profile `pid`."""
    return recalculate(pid)


def size_multiplier(pid, archetype):
    """Learned position-sizing multiplier (1.5x Boosted, 1.0x Active, 0.25x Throttled) for an archetype."""
    if not archetype or archetype not in ARCHETYPES:
        return MULT_ACTIVE
    st = db.get_kv(f"learner_state:{pid}", None)
    if not isinstance(st, dict) or "weights" not in st:
        st = recalculate(pid)
    return float((st.get("weights") or {}).get(archetype, MULT_ACTIVE))


# ---------------------------------------------------------------- recent rejected candidates tracking
def record_rejections(pid, considered, scan_ts=None):
    """Keep a rolling buffer of recent rejected scan candidates (for the AI Tuning Log export)."""
    if not considered:
        return
    prev = db.get_kv(f"scan_rejects:{pid}", []) or []
    ts = scan_ts or iso()
    fresh = []
    for r in considered:
        res = str(r.get("result") or "")
        if not res or res == "qualified":
            continue
        fresh.append({
            "ts": ts,
            "symbol": r.get("symbol") or "",
            "name": r.get("name") or "",
            "score": r.get("score") if r.get("score") is not None else r.get("pre"),
            "alpha": r.get("alpha"),
            "verdict": r.get("verdict") or "-",
            "horizon": r.get("horizon") or "-",
            "archetype": r.get("archetype") or "-",
            "reason": res,
        })
    # Merge keeping newest entry per symbol first, capped at 40 entries
    merged = fresh + prev
    dedup, seen = [], set()
    for item in merged:
        key = (item.get("symbol"), item.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        dedup.append(item)
        if len(dedup) >= 40:
            break
    db.set_kv(f"scan_rejects:{pid}", dedup)


def top_rejected(pid, limit=10):
    """Top N highest-scoring rejected candidates from recent scans."""
    items = list(db.get_kv(f"scan_rejects:{pid}", []) or [])
    if not items:
        last = db.get_kv(f"scan_last:{pid}", None) or {}
        for r in last.get("considered") or []:
            res = str(r.get("result") or "")
            if res and res != "qualified":
                items.append({
                    "ts": last.get("ts") or "",
                    "symbol": r.get("symbol") or "",
                    "score": r.get("score") if r.get("score") is not None else r.get("pre"),
                    "alpha": r.get("alpha"),
                    "verdict": r.get("verdict") or "-",
                    "horizon": r.get("horizon") or "-",
                    "archetype": r.get("archetype") or "-",
                    "reason": res,
                })
    items.sort(key=lambda x: (float(x.get("alpha") or x.get("score") or 0.0), x.get("ts") or ""), reverse=True)
    return items[:limit]


# ---------------------------------------------------------------- one-click Diagnostic AI Tuning Log (.md)
def tuning_log_markdown(pid):
    """Generate a clean, token-efficient Markdown diagnostic report for AI/human tuning review:
    1. Current Auto-Buy, Horizon & Risk Settings
    2. Strategy Archetype Self-Learning Performance Table
    3. Last 30 Closed Trades
    4. Top 10 Rejected Candidates from Recent Scans & Rejection Reasons
    """
    from . import scanner, tiers, trading
    p = trading.get_profile(pid)
    cfg = scanner.get_cfg(pid)
    st = recalculate(pid)
    k = st["kpis"]
    regime = scanner.market_regime()
    rt_fee = round(2.0 * charges.all_in_rate() * 100.0, 2)

    lines = [
        f"# PSX Smart Advisor — AI Diagnostic Tuning Log",
        f"- **Profile**: {p['name']} (ID {pid}, Epoch {p['epoch']}) | **Generated**: {iso()[:19]}",
        f"- **Market Regime**: {regime_tag(regime)} ({regime.get('label', '')}, sizing {regime.get('scale', 1.0):g}x)",
        f"- **Efficiency Summary**: Net P&L After Fees `PKR {k['net_pnl_after_fees']:+,.2f}` | PF `{k['profit_factor_label']}` | Win Rate `{k['win_rate_pct']:.1f}%` ({k['wins']}W/{k['losses']}L) | Avg Hold `W {k['avg_hold_winners']}d vs L {k['avg_hold_losers']}d` | Fees `PKR {k['total_fees']:,.2f}`",
        "",
        "## 1. Current Auto-Buy, Horizon & Risk Settings",
        "| Parameter | Value | Parameter | Value |",
        "|---|---|---|---|",
        f"| Aggressiveness Mode | `{tiers.aggressiveness_of(cfg)}` | Budget / Max Positions | `PKR {cfg['budget']:,.0f}` / `{cfg['max_positions']}` |",
        f"| Risk Split (Low/Med/High) | `{cfg['tier_low_pct']:g}/{cfg['tier_mid_pct']:g}/{cfg['tier_high_pct']:g}%` | Risk/Trade (L/M/H) | `{cfg['tier_risk_low']:g}/{cfg['tier_risk_mid']:g}/{cfg['tier_risk_high']:g}%` |",
        f"| Min / Max Score | `{cfg['min_score']:g}` / `{cfg['max_score']:g}` | Max Stocks / Sector | `{cfg['max_per_sector']}` (Cap `{cfg['max_sector_pct']:g}%`) |",
        f"| Min Daily Turnover | `PKR {cfg['min_turnover']:,.0f}` | Pyramiding | `{'ON (+' + str(cfg.get('pyramid_trigger_pct', 2.5)) + '%)' if cfg.get('pyramiding') else 'OFF'}` |",
        f"| RelVol >= 2x Priority | `{'ON' if cfg.get('relvol_priority') else 'OFF'}` | Regime Scaling (0.5x Bear) | `{'ON' if cfg.get('regime_scaling', True) else 'OFF'}` |",
        f"| Fee-Edge Gate | `>= {MIN_EXPECTED_EDGE_PCT:g}% net` (RT fee `{rt_fee:.2f}%`) | Adaptive Rules | `TimeStop >= {TIME_STOP_DAYS}d (±1%)`, `BE +3% -> 1.5x ATR(14)` |",
        f"| Short Horizon | Target `+{cfg.get('hz_short_target') or 6:g}%`, Trail `{cfg.get('hz_short_trail') or 2.5:g}%`, Partial `{'ON' if cfg.get('hz_short_partial', True) else 'OFF'}` | Medium Horizon | Target `+{cfg.get('hz_medium_target') or 15:g}%`, Trail `{cfg.get('hz_medium_trail') or 5:g}%`, Partial `{'ON' if cfg.get('hz_medium_partial', True) else 'OFF'}` |",
        f"| Long Horizon | Target `+{cfg.get('hz_long_target') or 25:g}%`, Trail `{cfg.get('hz_long_trail') or 8:g}%`, Partial `{'ON' if cfg.get('hz_long_partial', True) else 'OFF'}` | Profile Guardrails | Max Loss `{p['max_loss_pct']:g}%`, Max Alloc `{p['max_alloc_pct']:g}%`, Shariah `{'ON' if p['shariah_only'] else 'OFF'}` |",
        "",
        "## 2. Strategy Archetype Self-Learning Performance (Rolling 20 Trades)",
        "| Archetype | Trades | Win Rate % | Avg Net % | Profit Factor | Optimal Hold (d) | Multiplier | Learned Weight % | Status |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for a in st["archetypes"]:
        lines.append(
            f"| `{a['id']}` ({a['label']}) | {a['trades']} | {a['win_rate']:.1f}% | {a['avg_net_pct']:+.2f}% | "
            f"{a['profit_factor_label']} | {a['optimal_hold_days']:.1f} | {a['multiplier']:.2f}x | {a['learned_weight_pct']:.1f}% | **{a['status']}** |"
        )
    lines += [
        "",
        "### Market Regime Breakdown",
        "| Regime | Trades | Win Rate % | Avg Net % | Profit Factor | Avg Hold (d) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for rg in st["regimes"]:
        lines.append(f"| `{rg['id']}` | {rg['trades']} | {rg['win_rate']:.1f}% | {rg['avg_net_pct']:+.2f}% | {rg['profit_factor_label']} | {rg['avg_hold_days']:.1f} |")

    # Section 3: Last 30 Closed Trades
    sells = db.rows(
        "SELECT t.*, c.sector FROM trades t LEFT JOIN companies c ON c.symbol=t.symbol "
        "WHERE t.profile_id=? AND t.epoch=? AND t.side='SELL' ORDER BY t.id DESC LIMIT 30",
        (pid, p["epoch"]),
    )
    lines += [
        "",
        f"## 3. Last 30 Closed Trades ({len(sells)} shown)",
    ]
    if sells:
        lines += [
            "| Symbol | Sector | Horizon | Archetype | Entry | Exit | Hold (d) | Gross % | Fees (PKR) | Net % | Exit Reason |",
            "|---|---|---|---|---|---|---:|---:|---:|---:|---|",
        ]
        for t in sells:
            _, sec_lbl = nccpl.sector_for(t.get("sector"))
            hz_lbl = t.get("horizon") or "-"
            arch_lbl = t.get("archetype") or "-"
            entry_d = (t.get("entry_ts") or "")[:10] or "-"
            exit_d = (t.get("ts") or "")[:10] or "-"
            hold_d = int(t.get("hold_days") or 0)
            g_pct = _trade_gross_pct(t)
            n_pct = _trade_net_pct(t)
            fees = pkr(int(t.get("fee_p") or 0) + int(t.get("buy_fee_p") or 0))
            ek = t.get("exit_kind") or exit_kind_of(t.get("reason"), t.get("source"))
            lines.append(
                f"| {t['symbol']} | {sec_lbl} | {hz_lbl} | `{arch_lbl}` | {entry_d} | {exit_d} | {hold_d} | "
                f"{g_pct:+.2f}% | {fees:,.2f} | {n_pct:+.2f}% | {ek} |"
            )
    else:
        lines.append("_No closed trades recorded yet in this profile epoch._")

    # Section 4: Top 10 Rejected Candidates
    rej = top_rejected(pid, 10)
    lines += [
        "",
        f"## 4. Top 10 Rejected Candidates from Recent Scans ({len(rej)} shown)",
    ]
    if rej:
        lines += [
            "| Symbol | Score | Alpha | Verdict | Horizon | Archetype | Rejection Reason |",
            "|---|---:|---:|---|---|---|---|",
        ]
        for r in rej:
            sc_s = f"{r['score']:g}" if r.get("score") is not None else "-"
            al_s = f"{r['alpha']:g}" if r.get("alpha") is not None else "-"
            why = str(r.get("reason") or "").replace("|", "/").replace("\n", " ")[:140]
            lines.append(
                f"| {r.get('symbol', '-')} | {sc_s} | {al_s} | {r.get('verdict', '-')} | {r.get('horizon', '-')} | `{r.get('archetype', '-')}` | {why} |"
            )
    else:
        lines.append("_No rejected scan candidates recorded yet._")

    return "\n".join(lines) + "\n"
