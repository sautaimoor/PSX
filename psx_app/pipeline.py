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
from . import agents, charges, db, horizon, signals, trading
from .util import pkr, to_p, age_minutes

log = logging.getLogger("psx.pipeline")
STALE_QUOTE_MIN = 20
DEFAULT_HIGH_RISK_PCT, DEFAULT_SECTOR_PCT = 20.0, 25.0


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
    """What the robots may have invested together: the Auto-buy limit plus Asad's money, each only when switched on."""
    from . import asad, scanner
    a, s = scanner.get_cfg(pid), asad.get_cfg(pid)
    return (a["budget"] if a["on"] else 0.0) + (s["budget"] if s["on"] else 0.0)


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


def buy(pid, sym, comp, shares, source, why, cfg=None, hz=None):
    """Place the buy with its horizon plan saved (target, stop-loss, trailing stop). Returns (trade, plan)."""
    hz = hz or horizon.classify(sym, comp=comp, cfg=cfg)
    price = pkr(comp["price_p"])
    pl = horizon.plan(hz["horizon"], price, (hz.get("tech") or {}).get("atr"), cfg)
    stop_p, target_p = to_p(pl["stop"]), to_p(pl["target"])
    if not 0 < stop_p < comp["price_p"]:
        stop_p = max(int(comp["price_p"] * 0.97), 1)
    if target_p <= comp["price_p"]:
        target_p = comp["price_p"] + 1
    t = trading.place_order(pid, sym, "BUY", shares, source, why + f" | {pl['label']} plan: target {pl['target_pct']:g}%, "
                            + (f"trailing stop {pl['trail_pct']:g}%" if pl["trail_pct"] else f"stop {pl['stop_pct']:g}%"),
                            stop_p=stop_p, target_p=target_p, horizon=hz["horizon"], trail_pct=pl["trail_pct"])
    return t, pl


# ---------------------------------------------------------------- exits
def exits(pid, p, auto_sell, sell, note):
    """Sell (or, where selling is not allowed, alert about) every position whose horizon plan has been reached.

    `sell(h, why, source)` places the sale; `note(text, kind)` records a line for the Timeline. A plan sells when the price is at or under the
    stop (for a trailing plan: the highest price since the buy minus the trail) or at or over the target. A position you bought by hand is only
    sold when you handed it over to the autopilot; otherwise the Timeline alert from the stop/target check is all you get. Old quotes never sell.
    Returns the number of sales."""
    n = 0
    for h in db.rows("SELECT h.*, c.price_p px, c.quote_updated qu FROM holdings h JOIN companies c ON c.symbol=h.symbol "
                     "WHERE h.profile_id=? AND h.horizon IS NOT NULL", (pid,)):
        age = age_minutes(h["qu"])
        if not h["px"] or age is None or age > STALE_QUOTE_MIN:
            continue
        price = pkr(h["px"])
        stop, target = horizon.effective_stop(h), pkr(h["target_p"]) if h["target_p"] else None
        why = None
        if stop and price <= stop:
            lab = horizon.HORIZONS[h["horizon"]]["label"]
            why = (f"{lab} stop reached: PKR {price:,.2f} is at or under the " + (f"trailing stop of PKR {stop:,.2f} ({h['trail_pct']:g}% below the high of PKR {pkr(h['peak_p']):,.2f})"
                                                                         if h["trail_pct"] and h["peak_p"] and stop > pkr(h["stop_p"] or 0) else f"stop of PKR {stop:,.2f}"))
        elif target and price >= target:
            why = f"{horizon.HORIZONS[h['horizon']]['label']} target reached: PKR {price:,.2f} is at or over PKR {target:,.2f}"
        if not why:
            continue
        if h["manual_lock"] and not p["manage_manual"]:
            continue                                              # a hand-bought position: the stop/target alert tells you, you decide
        if not auto_sell:
            note(f"{h['symbol']}: {why}. Auto-sell is OFF so nothing was sold - your decision", "warn")
            continue
        try:
            sell({"symbol": h["symbol"], "shares": h["shares"]}, why, "AUTOPILOT")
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
