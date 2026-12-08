"""Auto-buy scanner: looks at every discovered company, ranks the ones with the best technical set-up and buys
within a spending limit the user sets. The normal autopilot cycle then manages those positions (guardrails and
STRONG SELL exits), because the buys are stored as AUTOPILOT trades, not manual ones.

Ranking is a transparent heuristic, not a profit forecast: it favours stocks whose Investing.com verdict is a fresh
STRONG BUY, with broad moving-average agreement, healthy (not overbought) RSI, positive MACD and momentum, and enough
volatility to give room to move. Nothing here can guarantee a profit.
"""
import logging
import threading
import time
from . import auto_learner, charges, config, db, dayscore, horizon, nccpl, pipeline, tiers, trading, signals, investing, xmlstore, market, agents
from .util import iso, now_pkt, age_minutes, to_p

log = logging.getLogger("psx.scanner")
RISK_TIERS = {"safe": ("SAFE",), "balanced": ("SAFE", "MEDIUM"), "all": ("SAFE", "MEDIUM", "HIGH"), "tiered": ("SAFE", "MEDIUM", "HIGH")}
DEFAULT_CFG = {"on": False, "auto_sell": True, "budget": 0.0, "max_positions": 5, "risk": "tiered", "min_score": 55.0, "max_score": 85.0, "shortlist": 12,
               "agent": "", "agent_min_score": 50.0,
               # guards (0 switches a guard off): thin stocks, one-sector portfolios, runaway buying
               # min_turnover = average daily turnover (price x volume, PKR, last 20 sessions): a penny stock trading millions of shares still has none
               "min_turnover": 10_000_000, "max_per_sector": 2, "max_buys_per_day": 3, "stop_after_loss_pct": 0.0,
               # portfolio risk caps, as % of the robots' budget: High Risk stocks together and any one sector (0 = off)
               "max_high_risk_pct": 20.0, "max_sector_pct": 25.0,
               # which horizons the auto-trader may buy; "validate": Asad's back-test must agree before a buy
               "horizons": ["short", "medium", "long"], "validate": True,
               # don't chase a stock that has already run (0 switches each limit off) and don't open tiny positions
               "max_rsi": 70.0, "max_gain_20d": 30.0, "max_gain_today": 5.0, "min_position": 20000,
               # Score Lab guardrails: only buy a Fit (or a stock with a positive test-part edge), with a way in for Long-Term value setups; skip a stock flagged Extended
               "score_lab_gate": False, "score_lab_value_fallback": True, "skip_extended": True,
               # Aggressiveness mode, pyramiding, market regime scaling, Stage 2 partial take-profit & trailing stops, self-learning engine
               "aggressiveness_mode": "custom",
               "pyramiding": False, "pyramid_trigger_pct": 2.5, "relvol_priority": False, "regime_scaling": True,
               "fee_edge_gate": True, "min_expected_edge_pct": 2.0, "self_learning_weights": True,
               "hz_short_trail": 2.5, "hz_short_partial": True, "hz_medium_partial": True, "hz_long_partial": True,
               # risk = "tiered": the budget is split into a Low / Medium / High Risk pool (Cautious 60/30/10) and each tier has its own rules (see tiers.py)
               **tiers.DEFAULTS}
MAX_SCAN_SECONDS = 300
_running = {}
_lock = threading.Lock()


def lab_skip(cfg, sym, hz, row):
    """The Score Lab guardrails for one shortlisted stock. Returns the sentence for the scan table when the stock is to be skipped, else None.
    1. Extended (today's Score Lab score is over 80 and its 80-100 band lost money): skipped until it pulls back to its best zone.
    2. With the Score Lab switch on: it must be a Fit or show a positive test-part edge, unless it is a Long-Term KSE-30 / dividend / low-P/E value setup
       and that way in is switched on."""
    need_gate = cfg.get("score_lab_gate")
    if not need_gate and not cfg.get("skip_extended"):
        return None
    try:
        lab = dayscore.lab_row(sym)
    except Exception as e:
        log.exception("score lab row for %s", sym)
        return f"Skipped: the Score Lab could not be read for it ({type(e).__name__})" if need_gate else None
    z = lab.get("zone")
    if z and z.get("best"):
        row["best_zone"] = z["best"]["label"]
    row["lab"] = lab.get("status")
    if cfg.get("skip_extended"):
        why = dayscore.extended_reason(z)
        if why:
            row["extended"] = True
            return why
    if need_gate:
        ok, why = dayscore.gate(lab)
        if ok:
            row["lab_note"] = why
            return None
        if cfg.get("score_lab_value_fallback") and hz["horizon"] == "long" and hz.get("fit") == "full":
            row["lab_note"] = "Long-Term value setup (KSE-30 / dividend / low P/E): allowed without a Score Lab Fit"
            return None
        return "Skipped: " + why
    return None


def get_cfg(pid):
    cfg = dict(DEFAULT_CFG)
    cfg.update(db.get_kv(f"scan:{pid}", {}) or {})
    cfg.pop("min_avg_volume", None)             # replaced by min_turnover: shares traded say nothing about money traded
    return cfg


def set_cfg(pid, raw):
    trading.get_profile(pid)
    cfg = get_cfg(pid)
    if "aggressiveness_mode" in raw and raw["aggressiveness_mode"] not in (None, ""):
        mode = str(raw["aggressiveness_mode"])
        if mode != "custom":
            if mode not in tiers.AGGRESSIVENESS_MODES:
                raise trading.OrderError("Aggressiveness mode must be conservative, balanced, aggressive, turbo or custom")
            only_mode = set(raw.keys()) <= {"aggressiveness_mode", "apply_mode"}
            if raw.get("apply_mode") or only_mode:
                cfg.update(tiers.mode_patch(mode))
    try:
        if "budget" in raw:
            cfg["budget"] = float(raw["budget"])
            if cfg["budget"] < 0:
                raise ValueError
        if "max_positions" in raw:
            cfg["max_positions"] = int(raw["max_positions"])
            if not 1 <= cfg["max_positions"] <= 20:
                raise ValueError
        if "min_score" in raw:
            cfg["min_score"] = float(raw["min_score"])
            if not 0 <= cfg["min_score"] <= 100:
                raise ValueError
        if "max_score" in raw:
            cfg["max_score"] = float(raw["max_score"])
            if not 0 <= cfg["max_score"] <= 100:
                raise ValueError
        if "agent_min_score" in raw:
            cfg["agent_min_score"] = float(raw["agent_min_score"])
            if not 0 <= cfg["agent_min_score"] <= 100:
                raise ValueError
    except (TypeError, ValueError):
        raise trading.OrderError("Budget must be a positive number, positions 1-20, minimum and maximum score 0-100")
    if cfg.get("max_score") and cfg["max_score"] < cfg["min_score"]:
        raise trading.OrderError("The maximum score (%g) cannot be below the minimum score (%g). Use 0 for no maximum" % (cfg["max_score"], cfg["min_score"]))
    for key, lo, hi, kind, label in (("min_turnover", 0, 10_000_000_000, int, "Minimum daily turnover (PKR)"),
                                     ("max_high_risk_pct", 0, 100, float, "Most in High Risk stocks (% of the budget)"),
                                     ("max_sector_pct", 0, 100, float, "Most in one sector (% of the budget)"),
                                     ("hz_short_target", 0, 100, float, "Short-term target (%)"), ("hz_short_stop", 0, 50, float, "Short-term stop-loss (%)"),
                                     ("hz_short_trail", 0, 50, float, "Short-term trailing stop (%)"),
                                     ("hz_medium_target", 0, 200, float, "Medium-term target (%)"), ("hz_medium_trail", 0, 50, float, "Medium-term trailing stop (%)"),
                                     ("hz_long_target", 0, 500, float, "Long-term target (%)"), ("hz_long_trail", 0, 50, float, "Long-term trailing stop (%)"),
                                     ("pyramid_trigger_pct", 0.5, 25, float, "Pyramiding add-on gain trigger (%)"),
                                     ("min_expected_edge_pct", 0, 20, float, "Minimum net expected edge after fees (%)"),
                                     ("max_per_sector", 0, 20, int, "Max stocks per sector"),
                                     ("max_buys_per_day", 0, 50, int, "Max new buys per day"),
                                     ("stop_after_loss_pct", 0, 50, float, "Stop after a loss of"),
                                     ("max_rsi", 0, 100, float, "Highest RSI to buy"),
                                     ("max_gain_20d", 0, 500, float, "Biggest 20-day rise to buy"),
                                     ("max_gain_today", 0, 10, float, "Biggest rise today to buy"),
                                     ("min_position", 0, 10_000_000, int, "Smallest purchase (PKR)"),
                                     ("tier_low_pct", 0, 100, float, "Low Risk share (%)"), ("tier_mid_pct", 0, 100, float, "Medium Risk share (%)"),
                                     ("tier_high_pct", 0, 100, float, "High Risk share (%)"),
                                     ("tier_risk_low", 0.1, 5, float, "Low Risk equity risk per position (%)"), ("tier_risk_mid", 0.1, 5, float, "Medium Risk equity risk per position (%)"),
                                     ("tier_risk_high", 0.1, 5, float, "High Risk equity risk per position (%)"),
                                     ("tier_mid_min_score", 0, 100, float, "Medium Risk minimum score"),
                                     ("tier_high_min_turnover", 0, 10_000_000_000, int, "High Risk minimum daily turnover (PKR)"),
                                     ("tier_high_stop", 0.5, 10, float, "High Risk hard stop-loss (%)")):
        if key in raw:
            try:
                v = raw[key]
                if isinstance(v, bool) or (kind is int and float(v) != int(float(v))):
                    raise ValueError
                v = kind(float(v))
                if not lo <= v <= hi:
                    raise ValueError
            except (TypeError, ValueError):
                raise trading.OrderError(f"{label} must be a {'whole ' if kind is int else ''}number from {lo} to {hi:,} (0 switches it off)")
            cfg[key] = v
    if "horizons" in raw:
        hs = raw["horizons"]
        if not isinstance(hs, (list, tuple)) or not hs or any(h not in horizon.HORIZONS for h in hs):
            raise trading.OrderError("Choose at least one horizon: short, medium or long")
        cfg["horizons"] = [h for h in horizon.HORIZONS if h in hs]
    for flag in ("validate", "score_lab_gate", "score_lab_value_fallback", "skip_extended",
                 "pyramiding", "relvol_priority", "regime_scaling", "fee_edge_gate", "self_learning_weights",
                 "hz_short_partial", "hz_medium_partial", "hz_long_partial"):
        if flag in raw:
            cfg[flag] = bool(raw[flag])
    if raw.get("tier_preset"):
        if raw["tier_preset"] not in tiers.PRESETS:
            raise trading.OrderError("The split must be cautious, balanced or growth (or type the three shares yourself)")
        cfg["tier_low_pct"], cfg["tier_mid_pct"], cfg["tier_high_pct"] = tiers.PRESETS[raw["tier_preset"]]
    if "risk" in raw:
        if raw["risk"] not in RISK_TIERS:
            raise trading.OrderError("Risk must be safe, balanced, all or tiered")
        cfg["risk"] = raw["risk"]
    if cfg["risk"] == "tiered" or any(k in raw for k in ("tier_low_pct", "tier_mid_pct", "tier_high_pct", "tier_preset")):
        try:
            tiers.check_split(cfg["tier_low_pct"], cfg["tier_mid_pct"], cfg["tier_high_pct"])
        except ValueError as e:
            raise trading.OrderError(str(e))
    if "agent" in raw:
        a = raw["agent"] or ""
        if a:
            ok, reason = agents.get(a).available()
            if not ok:
                raise trading.OrderError(reason)
        cfg["agent"] = a
    if "on" in raw:
        cfg["on"] = bool(raw["on"])
    if "auto_sell" in raw:
        cfg["auto_sell"] = bool(raw["auto_sell"])
    if raw.get("hand_over"):                         # "hand everything over": buy, sell and manage even manual positions
        cfg["on"], cfg["auto_sell"] = True, True
    if cfg["on"] and cfg["budget"] <= 0:
        raise trading.OrderError("Enter a spending limit (PKR) before turning auto-buy on")
    if cfg["on"] and ("budget" in raw or "on" in raw or raw.get("hand_over")):
        from . import asad
        asad.check_split(pid, auto_budget=cfg["budget"])
    before = db.get_kv(f"scan:{pid}", None)
    cfg["aggressiveness_mode"] = tiers.aggressiveness_of(cfg)
    db.set_kv(f"scan:{pid}", cfg)
    fields = {}
    if cfg["on"] or cfg["auto_sell"]:                # the autopilot has to be running for either to work
        fields["autopilot_on"] = 1
    if raw.get("hand_over"):
        fields["manage_manual"] = 1
    if fields:
        trading.update_profile(pid, fields)
    if before != cfg or raw.get("hand_over"):
        risk = {"safe": "Safe only", "balanced": "Safe + Medium", "all": "All risk levels",
                "tiered": "Low/Medium/High pools %g/%g/%g" % (cfg["tier_low_pct"], cfg["tier_mid_pct"], cfg["tier_high_pct"])}[cfg["risk"]]
        db.log_event(pid, "user", "Handed everything over to the autopilot" if raw.get("hand_over") else "Changed auto-buy / auto-sell settings",
                     {"children": [
                         {"t": f"Auto-buy {'ON' if cfg['on'] else 'OFF'}" + (f": limit PKR {cfg['budget']:,.0f}, up to {cfg['max_positions']} stocks, {risk}, minimum score {cfg['min_score']:g}" if cfg["on"] else ""), "k": "info"},
                         {"t": f"Auto-sell {'ON' if cfg['auto_sell'] else 'OFF'}" + ("" if cfg["auto_sell"] else " - the autopilot will only alert you, never sell"), "k": "warn" if not cfg["auto_sell"] else "info"}]
                         + ([{"t": "Also managing positions you bought by hand", "k": "info"}] if raw.get("hand_over") else [])})
    return cfg


def invested_by_scan(pid):
    """Cost basis (PKR) of open positions that the scanner opened and autopilot manages."""
    r = db.row(
        "SELECT COALESCE(SUM(h.cost_p),0) s, COUNT(*) n FROM holdings h JOIN profiles p ON p.id=h.profile_id "
        "WHERE h.profile_id=? AND h.manual_lock=0 AND EXISTS(SELECT 1 FROM trades t WHERE t.profile_id=h.profile_id "
        "AND t.epoch=p.epoch AND t.symbol=h.symbol AND t.side='BUY' AND t.reason LIKE 'AUTO-BUY%')", (pid,))
    return r["s"] / 100.0, r["n"]


def score(ma_buy, ma_sell, rsi, macd, mom20, vol, chg):
    """0-100 heuristic. Returns (score, parts)."""
    total = (ma_buy or 0) + (ma_sell or 0)
    breadth = 30.0 * ((ma_buy or 0) / total if total else 0.5)
    if rsi is None:
        r = 10.0
    elif 45 <= rsi <= 65:
        r = 20.0
    elif rsi < 45:
        r = 20.0 * max(0.0, (rsi - 25) / 20)
    elif rsi <= 75:
        r = 20.0 * (75 - rsi) / 10
    else:
        r = 0.0
    m = 10.0 if (macd is not None and macd > 0) else 0.0
    mo = 0.0 if (mom20 is None or mom20 <= 0) else 20.0 * min(mom20, 15.0) / 15.0
    up = 0.0 if vol is None else 20.0 * min(vol, 3.5) / 3.5
    pen = -10.0 if (chg is not None and chg >= 5.0) else 0.0          # don't chase a stock already near its daily limit
    return round(max(0.0, breadth + r + m + mo + up + pen), 1)


def _features(sym):
    return _hist_stats(sym)[0]


def _hist_stats(sym):
    """(20-day momentum %, average daily volume, average daily turnover in PKR) over the last 20 finished sessions. None where the history cannot say."""
    bars, _ = xmlstore.load_history(sym)
    closes = [b["c"] for b in bars]
    mom = (closes[-1] / closes[-21] - 1) * 100 if len(closes) > 21 and closes[-21] else None
    done = [b for b in bars if not b["provisional"] and b.get("v")][-20:]         # a day still in progress is left out: its volume is partial
    avg = sum(b["v"] for b in done) / len(done) if len(done) >= 5 else None
    turn = sum(b["v"] * b["c"] for b in done) / len(done) if len(done) >= 5 else None
    return mom, avg, turn


def sector_counts(pid):
    """{sector: stocks held in the profile} for every position, bought by hand or by a robot."""
    out = {}
    for r in db.rows("SELECT c.sector s FROM holdings h JOIN companies c ON c.symbol=h.symbol WHERE h.profile_id=? AND c.sector IS NOT NULL AND c.sector<>''", (pid,)):
        out[r["s"]] = out.get(r["s"], 0) + 1
    return out


def buys_today(pid):
    """Auto-buy purchases made today (Pakistan date) in this profile's current run."""
    p = trading.get_profile(pid)
    r = db.row("SELECT COUNT(*) n FROM trades WHERE profile_id=? AND epoch=? AND side='BUY' AND reason LIKE 'AUTO-BUY%' AND substr(ts,1,10)=?",
               (pid, p["epoch"], now_pkt().date().isoformat()))
    return r["n"]


def loss_stop_reason(pid, cfg):
    """Text when today's realized loss is past the profile's limit (so no more buying today), else None."""
    pct = cfg.get("stop_after_loss_pct") or 0
    if pct <= 0:
        return None
    net = trading.realized_report(pid)["net_realized"]
    equity = trading.portfolio(pid)["scorecard"]["equity"]
    if equity > 0 and net < 0 and -net >= equity * pct / 100.0:
        return f"Buying stopped for today: sales have lost PKR {-net:,.0f} today, which is past the {pct:g}% limit"
    return None


def chase_reason(cfg, rsi, mom, chg):
    """Text when the stock has already run too far to buy now (RSI, 20-day rise or today's rise past the profile's limits), else None."""
    lim = cfg.get("max_rsi") or 0
    if lim and rsi is not None and rsi > lim:
        return f"RSI {rsi:.0f} is above {lim:g}"
    lim = cfg.get("max_gain_20d") or 0
    if lim and mom is not None and mom > lim:
        return f"up {mom:.0f}% in 20 days (limit {lim:g}%)"
    lim = cfg.get("max_gain_today") or 0
    if lim and chg is not None and chg >= lim:
        return f"up {chg:.1f}% today (limit {lim:g}%)"
    return None


def _need_investing():
    return signals.signal_source_mode() == "investing"


def market_regime():
    """KSE-100 market regime relative to its 20-DMA.
    Downtrend (below 20-DMA): scale new position sizes by 0.5x and require positive NCCPL institutional sector flow.
    Uptrend (at/above 20-DMA): deploy 1.0x full aggressiveness sizing."""
    hist = [x for x in (db.get_kv("macro_hist:KSE-100", []) or []) if isinstance(x, dict) and x.get("c")]
    if len(hist) >= 20:
        closes = [float(x["c"]) for x in hist[-20:]]
        sma20 = sum(closes) / 20.0
        cached = db.get_kv("macro:KSE-100", None)
        last = float(cached["last"]) if isinstance(cached, dict) and cached.get("last") else closes[-1]
        if last < sma20:
            return {"regime": "downtrend", "label": "Downtrend (KSE-100 below 20-DMA)", "scale": 0.5,
                    "require_positive_flow": True, "kse100": round(last, 2), "sma20": round(sma20, 2), "source": "kse100_index"}
        return {"regime": "uptrend", "label": "Uptrend (KSE-100 above 20-DMA)", "scale": 1.0,
                "require_positive_flow": False, "kse100": round(last, 2), "sma20": round(sma20, 2), "source": "kse100_index"}
    from . import topstocks
    tr = topstocks.trend_now()
    lbl, pct = tr.get("label"), tr.get("above_pct")
    if lbl == "Downtrend":
        return {"regime": "downtrend", "label": f"Downtrend ({pct}% of KSE-100 above 20-DMA)", "scale": 0.5,
                "require_positive_flow": True, "above_pct": pct, "source": "kse100_breadth"}
    if lbl == "Uptrend":
        return {"regime": "uptrend", "label": f"Uptrend ({pct}% of KSE-100 above 20-DMA)", "scale": 1.0,
                "require_positive_flow": False, "above_pct": pct, "source": "kse100_breadth"}
    return {"regime": "neutral",
            "label": (f"{lbl} ({pct}% of KSE-100 above 20-DMA)" if pct is not None else "Neutral (KSE-100 20-DMA pending)"),
            "scale": 1.0, "require_positive_flow": False, "above_pct": pct, "source": "kse100_breadth"}


def sector_inflow_ranks(flows_5d=None):
    """Rank every NCCPL sector by 5-day institutional net inflow onto 0-100.
    Returns (ranks_by_code, flow_pts_by_code, flows_5d)."""
    fl = flows_5d if flows_5d is not None else nccpl.sector_flows(5)
    secs = (fl or {}).get("sectors") or {}
    if not fl or not fl.get("available") or not secs:
        return {}, {}, fl or {"available": False, "sectors": {}}
    ordered = sorted(secs.items(), key=lambda kv: kv[1].get("inst", 0.0))
    n = len(ordered)
    ranks = {}
    for idx, (code, s) in enumerate(ordered):
        if n > 1:
            ranks[code] = round(idx / (n - 1) * 100.0, 1)
        else:
            inst = s.get("inst", 0.0)
            ranks[code] = 100.0 if inst > 0 else (0.0 if inst < 0 else 50.0)
    maxabs = max((abs(s.get("inst", 0.0)) for s in secs.values()), default=0.0)
    flow_pts = {code: (round(50.0 + 50.0 * s.get("inst", 0.0) / maxabs, 1) if maxabs else 50.0) for code, s in secs.items()}
    return ranks, flow_pts, fl


def _blended_score(sc, comp, avg_turn, rvol, flow_pts):
    """Blended 0-100 score: 65% technicals + 20% liquidity + 15% NCCPL sector flow."""
    from . import topstocks
    price = (comp.get("price_p") or 0) / 100.0
    today_turn = price * (comp.get("volume") or 0)
    turn = max(today_turn, avg_turn or 0.0)
    tech_pts = min(100.0, max(0.0, float(sc or 0.0)))
    liq_pts = topstocks._liquidity_points(turn, rvol)
    return round(0.65 * tech_pts + 0.20 * liq_pts + 0.15 * float(flow_pts), 1)


def composite_alpha_score(blended_score, inflow_rank, rvol):
    """Composite Alpha Score = (0.50 * Blended_Score) + (0.30 * NCCPL_5d_Sector_Inflow_Rank) + (0.20 * Relative_Volume_Score).
    Returns (alpha_score, rvol_score)."""
    rvol_score = 50.0 if rvol is None else round(min(100.0, max(0.0, (float(rvol) - 0.5) / 1.5 * 100.0)), 1)
    alpha = round(0.50 * float(blended_score) + 0.30 * float(inflow_rank) + 0.20 * rvol_score, 1)
    return alpha, rvol_score


def _select_diversified(strong, slots, taken, cap_sector, considered):
    """Pick top candidates across DISTINCT sectors first before allowing a second stock in any sector.
    `strong` is already sorted in descending priority order (Composite Alpha Score, with RelVol >= 2.0x boost in Turbo Alpha)."""
    picks, used = [], set()
    # Pass 1: strictly distinct sectors not yet held/picked
    for item in strong:
        if len(picks) >= slots:
            break
        sym, sec = item[1], item[2].get("sector") or ""
        if sec and taken.get(sec, 0) > 0:
            continue
        if cap_sector and sec and taken.get(sec, 0) >= cap_sector:
            continue
        picks.append(item)
        used.add(sym)
        if sec:
            taken[sec] = taken.get(sec, 0) + 1
    # Pass 2+: fill remaining slots from sectors with lowest current count first, up to cap_sector
    while len(picks) < slots:
        eligible = []
        for idx, item in enumerate(strong):
            sym, sec = item[1], item[2].get("sector") or ""
            if sym in used:
                continue
            cnt = taken.get(sec, 0) if sec else 0
            if cap_sector and sec and cnt >= cap_sector:
                continue
            eligible.append((cnt, idx, item))
        if not eligible:
            break
        eligible.sort(key=lambda x: (x[0], x[1]))
        best = eligible[0][2]
        picks.append(best)
        used.add(best[1])
        sec = best[2].get("sector") or ""
        if sec:
            taken[sec] = taken.get(sec, 0) + 1
    for item in strong:
        sym, sec = item[1], item[2].get("sector") or ""
        if sym in used:
            continue
        if cap_sector and sec and taken.get(sec, 0) >= cap_sector:
            for r in considered:
                if r["symbol"] == sym and r.get("result") == "qualified":
                    r["result"] = f"sector limit: {taken[sec]} of your stocks are already in sector {sec}"
    return picks


def _candidates(pid, cfg, p, need_investing=None, stats=None, hist_cache=None):
    if need_investing is None:
        need_investing = _need_investing()
    stats = stats if stats is not None else {}
    risk_tiers = RISK_TIERS[cfg["risk"]]
    held = {h["symbol"] for h in db.rows("SELECT symbol FROM holdings WHERE profile_id=?", (pid,))}
    cap, in_sector = cfg.get("max_per_sector") or 0, sector_counts(pid)
    min_turn = cfg.get("min_turnover") or 0
    today = now_pkt().date().isoformat()
    tiered = tiers.is_on(cfg)
    rooms = {}
    if tiered:                                   # a tier whose pool is already used up cannot take another stock, so it must not use up a shortlist place
        exp, base, floor = pipeline.exposure(pid), pipeline.cap_base(pid, cfg["budget"]), cfg.get("min_position") or 1
        rooms = {k: tiers.pool_room(cfg, base, k, exp) >= floor for k in tiers.KEYS}
    out = []
    for c in db.rows("SELECT * FROM companies WHERE price_p>0 AND tier IN (%s)" % ",".join("?" * len(risk_tiers)), risk_tiers):
        s = c["symbol"]
        stats["scanned"] = stats.get("scanned", 0) + 1
        if s in held or trading.in_cooldown(pid, s):
            continue
        if p["shariah_only"] and c["shariah"] != "Islamic":
            continue
        tk = tiers.tier_of(c) if tiered else None
        if tiered and (tk is None or not rooms.get(tk)):
            stats["unrated" if tk is None else "pool_full"] = stats.get("unrated" if tk is None else "pool_full", 0) + 1
            continue
        if c["change_pct"] is not None and c["change_pct"] >= trading.CIRCUIT_PCT - 1.0:
            continue
        if db.row("SELECT 1 FROM trades WHERE profile_id=? AND symbol=? AND side='BUY' AND ts>=?", (pid, s, today)):
            continue
        if need_investing and not config.demo_mode() and investing.no_page_known(s):                   # no Investing.com page: it can never get a STRONG BUY,
            continue                                                                  # so it must not use up a shortlist place
        sig = signals.best(s)
        if not sig or not sig.get("reliable") or sig.get("verdict") in ("SELL", "STRONG SELL"):
            continue
        if cap and c["sector"] and in_sector.get(c["sector"], 0) >= cap:
            stats["sector_full"] = stats.get("sector_full", 0) + 1
            continue
        mom, avg_vol, avg_turn = _hist_stats(s)
        if hist_cache is not None:
            hist_cache[s] = (mom, avg_vol, avg_turn)
        if chase_reason(cfg, sig.get("rsi"), mom, c["change_pct"]):
            stats["chasing"] = stats.get("chasing", 0) + 1
            continue
        floor_t = tiers.min_turnover(cfg, tk) if tiered else min_turn
        if floor_t:
            if avg_turn is None:
                stats["no_volume"] = stats.get("no_volume", 0) + 1
                continue
            if avg_turn < floor_t:
                stats["low_volume"] = stats.get("low_volume", 0) + 1
                continue
        pre = score(sig.get("ma_buy"), sig.get("ma_sell"), sig.get("rsi"), sig.get("macd"), mom, c["volatility"], c["change_pct"])
        out.append((pre, s, c, mom))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


_scan_locks = {}


def scan(pid, force=False, log=True):
    """One scan-and-buy pass. Only one scan per profile at a time, otherwise two could buy the same stock."""
    with _lock:
        lk = _scan_locks.setdefault(pid, threading.Lock())
    if not lk.acquire(blocking=False):
        return {"ts": iso(), "bought": [], "considered": [], "notes": ["A scan is already running for this profile"]}
    try:
        return _scan(pid, force, log)
    finally:
        lk.release()


def _scan(pid, force=False, log=True):
    cfg = get_cfg(pid)
    p = trading.get_profile(pid)
    res = {"ts": iso(), "bought": [], "considered": [], "notes": [], "trade_ids": []}
    if p["paused"]:
        res["notes"].append("Profile is paused")
    elif cfg["budget"] <= 0:
        res["notes"].append("No spending limit set")
    elif not force and p["market_hours_only"] and not market.is_open():
        res["notes"].append("Market closed")
    else:
        used, n_open = invested_by_scan(pid)
        remaining = cfg["budget"] - used
        slots = cfg["max_positions"] - n_open
        res.update(limit=cfg["budget"], used=round(used, 2), remaining=round(max(remaining, 0), 2))
        today_n, day_cap, stop_why = buys_today(pid), cfg.get("max_buys_per_day") or 0, loss_stop_reason(pid, cfg)
        if day_cap and slots > 0 and today_n >= day_cap:
            res["notes"].append(f"Daily buy limit reached ({today_n} of {day_cap} new buys today)")
            slots = 0
        elif day_cap:
            slots = min(slots, day_cap - today_n)
        if stop_why:
            res["notes"].append(stop_why)
            slots = 0
        if remaining < 1:
            res["notes"].append(f"Spending limit reached (PKR {used:,.0f} of {cfg['budget']:,.0f} in use)")
        elif slots <= 0:
            if cfg["max_positions"] - n_open <= 0:
                res["notes"].append(f"Already holding {n_open} auto-bought positions (maximum {cfg['max_positions']})")
        else:
            skipped, cap_sector, hist_cache = {}, cfg.get("max_per_sector") or 0, {}
            regime = market_regime() if cfg.get("regime_scaling", True) else {"regime": "neutral", "label": "Regime scaling off", "scale": 1.0, "require_positive_flow": False}
            reg_tag = auto_learner.regime_tag(regime)
            res["regime"] = {**regime, "tag": reg_tag}
            if regime["regime"] == "downtrend":
                res["notes"].append(f"Market Regime: {regime['label']} — scaling new position sizes by 0.5x and requiring positive NCCPL institutional sector flow")
            sec_ranks, sec_flow_pts, _flows5 = sector_inflow_ranks()
            all_cands = _candidates(pid, cfg, p, stats=skipped, hist_cache=hist_cache)
            cands = all_cands[:cfg["shortlist"]]
            res["stages"] = {"scanned": skipped.get("scanned", 0), "passed_filters": len(all_cands), "shortlist": len(cands), "validated": 0, "bought": 0}
            agent_id, agent_note = pipeline.validator(cfg)
            if agent_note:
                res["notes"].append(agent_note)
            if skipped.get("low_volume"):
                res["notes"].append(f"{skipped['low_volume']} stocks left out: average daily turnover under PKR {cfg['min_turnover']:,}")
            if skipped.get("no_volume"):
                res["notes"].append(f"{skipped['no_volume']} stocks left out: not enough volume history to check the turnover")
            if skipped.get("chasing"):
                res["notes"].append(f"{skipped['chasing']} stocks left out: already ran too far (RSI, 20-day rise or today's rise past your limits)")
            if skipped.get("sector_full"):
                res["notes"].append(f"{skipped['sector_full']} stocks left out: their sector already has {cfg['max_per_sector']} of your stocks")
            if skipped.get("pool_full"):
                res["notes"].append(f"{skipped['pool_full']} stocks left out: the pool of their risk tier is already full")
            if skipped.get("unrated"):
                res["notes"].append(f"{skipped['unrated']} stocks left out: no risk rating yet (too little price history), so no tier pool applies")
            if not cands:
                res["notes"].append("No stock passed the first filters (risk level, Shariah, circuit, cooldown, weak local indicators)")
            started, strong = time.time(), []
            strict_inv = _need_investing()
            for pre, sym, comp, mom in cands:
                if time.time() - started > MAX_SCAN_SECONDS:
                    res["notes"].append("Stopped early: scan time limit reached; the rest are checked next time")
                    break
                sig = signals.get_signal(sym)
                row = {"symbol": sym, "name": comp["name"], "pre": pre, "verdict": sig.get("verdict"), "source": sig.get("source")}
                if sig.get("verdict") != "STRONG BUY":
                    row["result"] = f"verdict {sig.get('verdict')}"
                elif not signals.may_trigger_buy(sig):
                    row["result"] = "no fresh Investing.com verdict" if strict_inv else "signal not fresh or reliable"
                else:
                    sc = score(sig.get("ma_buy"), sig.get("ma_sell"), sig.get("rsi"), sig.get("macd"), mom, comp["volatility"], comp["change_pct"])
                    _, avg_vol, avg_turn = hist_cache.get(sym) or _hist_stats(sym)
                    rvol = round((comp["volume"] or 0) / avg_vol, 2) if avg_vol and comp.get("volume") else None
                    sec_code, _ = nccpl.sector_for(comp.get("sector"))
                    inflow_rank = sec_ranks.get(sec_code, 50.0)
                    flow_pts = sec_flow_pts.get(sec_code, 50.0)
                    fsec = ((_flows5 or {}).get("sectors") or {}).get(sec_code) or {}
                    fut_aligned = bool(fsec.get("fut_aligned"))
                    fut_crowding = bool(fsec.get("fut_crowding"))
                    fut_note = fsec.get("fut_note") or ""
                    blended = _blended_score(sc, comp, avg_turn, rvol, flow_pts)
                    alpha, rvol_sc = composite_alpha_score(blended, inflow_rank, rvol)
                    if fut_aligned:
                        alpha = round(min(100.0, alpha + 5.0), 1)
                    elif fut_crowding:
                        alpha = round(max(0.0, alpha - 5.0), 1)
                    row.update(score=sc, alpha=alpha, blended=blended, inflow_rank=inflow_rank, rvol=rvol,
                               fut_signal=fsec.get("fut_signal") or "neutral", fut_crowding=fut_crowding,
                               fut_aligned=fut_aligned, fut_note=fut_note,
                               rsi=sig.get("rsi"), mom=None if mom is None else round(mom, 1))
                    zb = ((dayscore.zones().get(sym) or {}).get("best") or {}).get("label")
                    if zb:
                        row["best_zone"] = zb                                  # the score band that paid best for this stock in the Score Lab test
                    tk = tiers.tier_of(comp) if tiers.is_on(cfg) else None
                    if tiers.is_on(cfg):
                        row["tier"] = tk
                    min_sc = tiers.min_score(cfg, tk) if tk else cfg["min_score"]
                    chase = chase_reason(cfg, sig.get("rsi"), mom, comp["change_pct"])      # the fresh verdict may carry a newer RSI than the saved one
                    if chase:
                        row["result"] = "not chasing: " + chase
                    elif sc < min_sc:
                        row["result"] = f"score {sc} below minimum {min_sc:g}" + (" for Medium Risk stocks" if tk == "mid" and min_sc > cfg["min_score"] else "")
                    elif cfg.get("max_score") and sc > cfg["max_score"]:
                        row["result"] = f"score {sc} above the cap {cfg['max_score']:g}: already extended, not chasing"
                        skipped["extended"] = skipped.get("extended", 0) + 1
                    else:
                        ok, why_agent, ar = True, "", None
                        hz = horizon.classify(sym, comp=comp, cfg=cfg)
                        tier_why = None
                        if tiers.is_on(cfg):                                    # the tier's own rules choose the horizon (and can refuse the stock)
                            tier_why, hz = tiers.gate(cfg, comp, sc, hz, pipeline.allowed_horizons(cfg))
                        row["horizon"] = hz["horizon"]
                        arch = auto_learner.classify_archetype(sym, comp=comp, hz=hz, sig=sig, rvol=rvol, flow=fsec or hz.get("flow"))
                        row["archetype"], row["regime"] = arch, reg_tag
                        lab_why = lab_skip(tiers.lab_cfg(cfg, tk), sym, hz, row) if not tier_why and hz["horizon"] in pipeline.allowed_horizons(cfg) else None
                        if tier_why:
                            ok, why_agent = False, tier_why
                            skipped["tier_rule"] = skipped.get("tier_rule", 0) + 1
                        elif hz["horizon"] not in pipeline.allowed_horizons(cfg):
                            ok, why_agent = False, f"horizon {horizon.HORIZONS[hz['horizon']]['label']} is not switched on for Auto-buy"
                        elif lab_why:
                            ok, why_agent = False, lab_why
                            skipped["lab_extended" if row.get("extended") else "lab_gate"] = skipped.get("lab_extended" if row.get("extended") else "lab_gate", 0) + 1
                        elif regime.get("require_positive_flow"):
                            fl = hz.get("flow") or horizon.flow_view(comp.get("sector"))
                            if not fl.get("known") or (fl.get("inflow_5d") or 0) <= 0:
                                ok = False
                                why_agent = "Skipped (KSE-100 Downtrend): requires positive 5-day NCCPL institutional sector flow"
                                skipped["regime_flow"] = skipped.get("regime_flow", 0) + 1
                        if ok and cfg.get("fee_edge_gate", True):
                            pcfg_chk = tiers.plan_cfg(cfg, tk) if tk else cfg
                            pl_chk = horizon.plan(hz["horizon"], comp["price_p"] / 100.0, (hz.get("tech") or {}).get("atr"), pcfg_chk)
                            edge_ok, edge_info = auto_learner.expected_edge_check(
                                comp["price_p"], to_p(pl_chk["target"]), min_edge_pct=cfg.get("min_expected_edge_pct", auto_learner.MIN_EXPECTED_EDGE_PCT)
                            )
                            row["net_edge_pct"] = edge_info["net_edge_pct"]
                            if not edge_ok:
                                ok, why_agent = False, edge_info["reason"]
                                skipped["fee_edge"] = skipped.get("fee_edge", 0) + 1
                        if ok and agent_id:                                     # stage 2: Asad's back-test (or the agent chosen in the settings) must agree
                            ok, why_agent, ar = agents.gate(agent_id, sym, cfg["agent_min_score"])
                            row["agent"] = {"verdict": ar["verdict"], "score": ar["score"]} if ar else {"verdict": "unavailable"}
                        if ok:
                            row["result"] = "qualified"
                            strong.append((alpha, sym, comp, sig, mom, hz, sc, rvol, arch))
                            res["stages"]["validated"] += 1
                        else:
                            row["result"] = why_agent
                res["considered"].append(row)
                if strict_inv and investing.is_blocked():
                    res["notes"].append("Investing.com is blocking requests; stopped. Remaining stocks are checked next time")
                    break
            if skipped.get("tier_rule"):
                res["notes"].append(f"{skipped['tier_rule']} stocks left out by their risk tier's rules (horizon, score or NCCPL inflow)")
            if skipped.get("regime_flow"):
                res["notes"].append(f"{skipped['regime_flow']} stocks left out by Downtrend regime: no positive 5-day NCCPL institutional sector inflow")
            if skipped.get("fee_edge"):
                res["notes"].append(f"{skipped['fee_edge']} stocks left out by Fee-Edge Gate: net expected upside after PSX charges under {cfg.get('min_expected_edge_pct', 2.0):g}%")
            if skipped.get("lab_extended"):
                res["notes"].append(f"{skipped['lab_extended']} stocks deferred: flagged Extended by the Score Lab (their score is in a band that lost money for them), wait for a pullback to their best zone")
            if skipped.get("lab_gate"):
                res["notes"].append(f"{skipped['lab_gate']} stocks left out: not a Score Lab Fit and no positive test-part edge")
            if skipped.get("extended"):
                res["notes"].append(f"{skipped['extended']} stocks left out: their score is above the cap of {cfg['max_score']:g} (already extended; bought on the way up instead of at its start)")
            if cfg.get("relvol_priority"):
                strong.sort(key=lambda x: (1 if (x[7] or 0) >= 2.0 else 0, x[0], x[6]), reverse=True)
            else:
                strong.sort(key=lambda x: (x[0], x[6]), reverse=True)
            picks = _select_diversified(strong, slots, sector_counts(pid), cap_sector, res["considered"])
            if picks:
                equity = trading.portfolio(pid)["scorecard"]["equity"]
                fee_mult = 1 + charges.all_in_rate()
                regime_scale = float(regime.get("scale", 1.0))
                base_per = min(remaining / len(picks), equity * p["max_alloc_pct"] / 100.0) * regime_scale
                exp = pipeline.exposure(pid)
                for alpha, sym, comp, sig, mom, hz, sc, rvol, arch in picks:
                    cash = trading.get_profile(pid)["cash_p"] / 100.0
                    tk, pcfg, tier_note = None, cfg, ""
                    learn_mult = auto_learner.size_multiplier(pid, arch) if cfg.get("self_learning_weights", True) else 1.0
                    per = min(base_per * learn_mult, equity * p["max_alloc_pct"] / 100.0 * regime_scale)
                    if tiers.is_on(cfg):
                        tk, pcfg = tiers.tier_of(comp), tiers.plan_cfg(cfg, tiers.tier_of(comp))
                        price = comp["price_p"] / 100.0
                        stop = horizon.plan(hz["horizon"], price, (hz.get("tech") or {}).get("atr"), pcfg)["stop"]
                        room = tiers.pool_room(cfg, pipeline.cap_base(pid, cfg["budget"]), tk, exp)
                        by_risk = tiers.risk_spend(cfg, tk, equity, price, stop) * regime_scale * learn_mult
                        per = min(by_risk, equity * p["max_alloc_pct"] / 100.0 * regime_scale, room / fee_mult)
                        tier_note = (f"{tiers.LABEL[tk]} pool: PKR {room:,.0f} free; sized so a stop-out loses {cfg.get('tier_risk_' + tk):g}% of the profile "
                                     f"(PKR {by_risk:,.0f} by that rule)")
                        if per < 1:
                            res["notes"].append(f"{sym}: the {tiers.LABEL[tk]} pool has no room left")
                            continue
                    spend = min(per, cash, remaining)
                    spend, cap_note = pipeline.fit_spend(pid, comp, spend, pipeline.cap_base(pid, cfg["budget"]), cfg, exp)
                    full_shares = charges.fit_shares(int(spend / ((comp["price_p"] / 100.0) * fee_mult)), comp["price_p"], int(round(cash * 100)))
                    if full_shares < 1:
                        res["notes"].append(f"{sym}: " + (cap_note or f"share price is above the amount available for it (PKR {spend:,.0f})"))
                        continue
                    floor = cfg.get("min_position") or 0
                    if floor and full_shares * comp["price_p"] / 100.0 < floor:
                        res["notes"].append(f"{sym}: only PKR {full_shares * comp['price_p'] / 100.0:,.0f} is available for it, under the smallest purchase of PKR {floor:,.0f}; skipped"
                                            + (f" ({cap_note})" if cap_note else ""))
                        continue
                    if cap_note:
                        res["notes"].append(f"{sym}: bought a smaller amount. {cap_note}")
                    pyr_on = bool(cfg.get("pyramiding")) and full_shares >= 2
                    shares = max(1, full_shares // 2) if pyr_on else full_shares
                    addon_shares = full_shares - shares if pyr_on else 0
                    why = (f"AUTO-BUY score {sc:g} (alpha {alpha:g}): MAs {sig.get('ma_buy')}b/{sig.get('ma_sell')}s, RSI {sig.get('rsi')}, "
                           f"20d {'-' if mom is None else f'{mom:+.1f}%'}, vol {comp['volatility'] and round(comp['volatility'], 1)}%"
                           + (f", RelVol {rvol:.1f}x" if rvol else "")
                           + (f" | {tiers.LABEL[tk]} tier" if tk else "")
                           + (f" | {arch} ({learn_mult:g}x)" if learn_mult != 1.0 else f" | {arch}")
                           + (" | 0.5x Downtrend scale" if regime_scale < 1.0 else "")
                           + (" | Pyramid 1/2 (50% initial tranche)" if pyr_on else ""))
                    try:
                        t, pl = pipeline.buy(pid, sym, comp, shares, "AUTOPILOT", why, pcfg, hz, archetype=arch, regime=reg_tag)
                        if pyr_on:
                            hrow = db.row("SELECT opened FROM holdings WHERE profile_id=? AND symbol=?", (pid, sym))
                            pipeline.set_pos_meta(pid, sym, {
                                "opened": hrow["opened"] if hrow else iso(),
                                "pyramid_enabled": True, "pyramid_stage": 1,
                                "initial_entry_p": comp["price_p"],
                                "target_shares": full_shares, "addon_shares": addon_shares,
                                "target_spend": round(spend, 2),
                                "trigger_pct": float(cfg.get("pyramid_trigger_pct") or 2.5),
                            })
                        res["trade_ids"].append(t["id"])
                        res["bought"].append({"symbol": sym, "shares": t["shares"], "price": t["price"], "score": sc, "alpha": alpha,
                                              "rvol": rvol, "horizon": hz["horizon"], "tier": tk, "archetype": arch, "regime": reg_tag,
                                              "learner_mult": learn_mult, "pyramiding": pyr_on, "target_shares": full_shares,
                                              "target": pl["target"], "stop": pl["stop"], "trail_pct": pl["trail_pct"],
                                              "amount": round(t["shares"] * t["price"], 2), "why": why})
                        remaining -= t["shares"] * t["price"] * fee_mult
                        pipeline.bought(exp, comp, t["shares"] * t["price"])
                        res["stages"]["bought"] += 1
                    except trading.OrderError as e:
                        res["notes"].append(f"{sym}: buy blocked ({e})")
            elif cands:
                res["notes"].append("No stock has a fresh Investing.com STRONG BUY with a high enough score right now" if strict_inv
                                    else "No stock has a STRONG BUY with a high enough score right now")
    auto_learner.record_rejections(pid, res.get("considered"), res.get("ts"))
    db.set_kv(f"scan_last:{pid}", res)
    if log:
        db.log_event(pid, "scan", scan_title(res), scan_detail(res))
    return res


def scan_title(res):
    if res["bought"]:
        return "Auto-buy scan: bought " + ", ".join(f"{b['shares']} {b['symbol']}" for b in res["bought"])
    return "Auto-buy scan: nothing bought" + (f" - {res['notes'][0]}" if res["notes"] else "")


def scan_detail(res):
    kids = []
    cons = res.get("considered") or []
    if cons:
        q = sum(1 for c in cons if c.get("result") == "qualified")
        kids.append({"t": f"Checked the {len(cons)} best-looking stocks; {q} had a STRONG BUY with a high enough score", "k": "info"})
    for b in res["bought"]:
        hz = horizon.HORIZONS.get(b.get("horizon") or "", {}).get("label")
        kids.append({"t": f"Picked {b['symbol']} (score {b['score']:g}" + (f", {hz}: target PKR {b['target']:,.2f}, " + (f"trailing stop {b['trail_pct']:g}%" if b.get("trail_pct") else f"stop PKR {b['stop']:,.2f}") if hz else "")
                     + f"): {b['why'].split(': ', 1)[-1]}", "k": "buy"})
    for c in cons:
        if c.get("result") != "qualified":
            kids.append({"t": f"Skipped {c['symbol']}: {c['result']}", "k": "skip"})
    kids += [{"t": n, "k": "warn"} for n in res.get("notes", [])]
    return {"children": kids[:16], "trade_ids": res.get("trade_ids", [])}


def maybe_scan(pid):
    """Called from the autopilot cycle (which writes the timeline entry). Returns the scan result or None if auto-buy is off."""
    if not get_cfg(pid)["on"]:
        return None
    return scan(pid, log=False)


def start_background(pid, force=True):
    """Manual 'Scan & buy now': runs in a thread because Investing.com requests are deliberately slow."""
    with _lock:
        if _running.get(pid):
            return False
        _running[pid] = True
    db.set_kv(f"scan_state:{pid}", {"running": True, "started": iso()})

    def work():
        try:
            scan(pid, force=force, log=True)
        except Exception as e:
            log.exception("scan failed")
            db.set_kv(f"scan_last:{pid}", {"ts": iso(), "bought": [], "considered": [], "notes": [f"Scan failed: {e}"]})
        finally:
            db.set_kv(f"scan_state:{pid}", {"running": False, "finished": iso()})
            _running[pid] = False
    threading.Thread(target=work, daemon=True).start()
    return True


def state(pid):
    cfg = get_cfg(pid)
    used, n = invested_by_scan(pid)
    st = db.get_kv(f"scan_state:{pid}", {}) or {}
    if st.get("running") and (age_minutes(st.get("started")) or 0) > 15:     # leftover from a killed process
        st = {"running": False}
    out = {"config": cfg, "used": round(used, 2), "open_positions": n, "running": bool(st.get("running")),
           "last": db.get_kv(f"scan_last:{pid}", None)}
    out["tiers"] = {"on": tiers.is_on(cfg), "preset": tiers.preset_of(cfg), "presets": {k: list(v) for k, v in tiers.PRESETS.items()},
                    "labels": tiers.PRESET_LABEL, "pools": tiers.summary(cfg, pipeline.cap_base(pid, cfg["budget"]), pipeline.exposure(pid))}
    out["aggressiveness"] = {
        "mode": tiers.aggressiveness_of(cfg),
        "order": list(tiers.AGGRESSIVENESS_ORDER),
        "modes": tiers.AGGRESSIVENESS_MODES,
        "regime": market_regime(),
    }
    return out
