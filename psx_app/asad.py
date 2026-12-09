"""Asad: the agent that invests on its own, with its own budget, next to Auto-buy.

A profile's money is split between two managers that work at the same time:
  - Auto-buy: rule-based. You give it a spending limit and a risk level.
  - Asad:     an analyst built on the PyBroker backtesting engine. You only tell him how much money he may invest.
Each manager has its own budget and its own positions, and the two budgets together cannot be more than the profile is
worth. Asad looks at the market's best technical set-ups, tests simple trading rules on each stock's own price history
(fees included) and buys the ones whose rule says "buy now" and has a decent track record. He sells the stocks he bought
when his rule turns to "sell". The profile's Max profit and Max loss limits and the Investing.com STRONG SELL exit
still apply to every stock, so Asad cannot hold a loser past the profile's limit.

Honest limits: his opinion comes from past daily prices; it is not a forecast. Simulated money only.
"""
import logging
import threading
import time
from . import agents, charges, db, horizon, market, pipeline, scanner, trading
from .agents import AgentError
from .util import iso, now_pkt

log = logging.getLogger("psx.asad")
ENGINE = "pybroker"
DEFAULT_CFG = {"on": False, "budget": 0.0, "max_positions": 5, "min_score": 50.0, "strategy": "auto", "stop_loss_pct": 5.0, "shortlist": 25}
MIN_BARS = 120
MAX_RUN_SECONDS = 300
_locks, _guard = {}, threading.Lock()
_running = set()


def get_cfg(pid):
    cfg = dict(DEFAULT_CFG)
    cfg.update(db.get_kv(f"asad:{pid}", {}) or {})
    return cfg


def engine():
    return agents.get(ENGINE)


def available():
    return engine().available()


def invested(pid):
    """(cost in PKR, number of positions) of the open positions Asad opened."""
    own = trading.owners(pid)
    mine = [s for s, o in own.items() if o == "asad"]
    if not mine:
        return 0.0, 0
    r = db.rows("SELECT symbol, cost_p FROM holdings WHERE profile_id=?", (pid,))
    return sum(x["cost_p"] for x in r if x["symbol"] in mine) / 100.0, len(mine)


def check_split(pid, auto_budget=None, asad_budget=None):
    """The managers' budgets together cannot be more than the profile is worth. Only checked while Asad or Gemini is on,
    so a profile that uses only Auto-buy behaves exactly as before."""
    from . import gemini_trader
    a_cfg, s_cfg, g_cfg = scanner.get_cfg(pid), get_cfg(pid), gemini_trader.get_cfg(pid)
    asad_on = s_cfg["on"] or asad_budget is not None
    gem_on = bool(g_cfg["on"])
    if not asad_on and not gem_on:
        return
    auto = (scanner.get_cfg(pid)["budget"] if auto_budget is None else auto_budget) if (a_cfg["on"] or auto_budget is not None) else 0.0
    mine = (s_cfg["budget"] if asad_budget is None else asad_budget) if asad_on else 0.0
    gem = g_cfg["budget"] if gem_on else 0.0
    equity = trading.portfolio(pid)["scorecard"]["equity"]
    if auto + mine + gem > equity + 0.5:
        raise trading.OrderError(
            f"Auto-buy (PKR {auto:,.0f}), Asad (PKR {mine:,.0f}) and Gemini AI (PKR {gem:,.0f}) together are more than this profile is worth (PKR {equity:,.0f}). "
            f"Lower one of the budgets so they fit: they share the same money.")


def set_cfg(pid, raw):
    trading.get_profile(pid)
    cfg = get_cfg(pid)
    try:
        if "budget" in raw:
            cfg["budget"] = float(raw["budget"])
            if cfg["budget"] < 0:
                raise ValueError
        if "max_positions" in raw:
            cfg["max_positions"] = int(raw["max_positions"])
            if not 1 <= cfg["max_positions"] <= 20:
                raise ValueError
    except (TypeError, ValueError):
        raise trading.OrderError("Money for Asad must be a positive number and the number of stocks 1-20")
    if "on" in raw:
        cfg["on"] = bool(raw["on"])
    if cfg["on"]:
        if cfg["budget"] <= 0:
            raise trading.OrderError("Tell Asad how much money he can invest (PKR) before you turn him on")
        ok, reason = available()
        if not ok:
            raise trading.OrderError(f"Asad cannot start: {reason}")
        if "on" in raw or "budget" in raw:
            check_split(pid, asad_budget=cfg["budget"])
    before = db.get_kv(f"asad:{pid}", None)
    db.set_kv(f"asad:{pid}", cfg)
    if cfg["on"]:
        trading.update_profile(pid, {"autopilot_on": 1})          # the autopilot cycle is what runs Asad
    if before != cfg:
        db.log_event(pid, "user", (f"Asad is on: he may invest up to PKR {cfg['budget']:,.0f} in at most {cfg['max_positions']} stocks"
                                   if cfg["on"] else "Asad is off: he will not buy anything new"))
    return cfg


# ---------------------------------------------------------------- the run
def _candidates(pid, cfg, p):
    out = []
    sc = scanner.get_cfg(pid)                  # the liquidity floor is shared: Asad does not buy a stock Auto-buy would call too thin
    for pre, sym, comp, mom in scanner._candidates(pid, {"risk": "all", "min_turnover": sc["min_turnover"]}, p, need_investing=False):
        if (comp["bars"] or 0) >= MIN_BARS:
            out.append((pre, sym, comp))
    return out


def _evaluate(sym, cfg, force=False):
    return engine().evaluate(sym, strategy=cfg["strategy"], stop_loss_pct=cfg["stop_loss_pct"], force=force)


def run(pid, force=False):
    """One pass: sell the stocks Asad owns whose rule says sell, then buy new ones within his budget. Returns None when he is off.
    Only one pass per profile at a time, otherwise two could buy the same stock."""
    with _guard:
        lk = _locks.setdefault(pid, threading.Lock())
    if not lk.acquire(blocking=False):
        return {"ts": iso(), "bought": [], "sold": [], "considered": [], "notes": ["Asad is already working on this profile"], "trade_ids": []}
    try:
        return _run(pid, force)
    finally:
        lk.release()


def start_background(pid):
    """'Run Asad now' from the page: returns False when he is already running."""
    with _guard:
        if pid in _running:
            return False
        _running.add(pid)

    def work():
        try:
            run(pid, force=True)
        except Exception:
            log.exception("asad run")
        finally:
            with _guard:
                _running.discard(pid)
    threading.Thread(target=work, daemon=True, name=f"asad-{pid}").start()
    return True


def _run(pid, force):
    cfg = get_cfg(pid)
    if not cfg["on"]:
        return None
    p = trading.get_profile(pid)
    res = {"ts": iso(), "bought": [], "sold": [], "considered": [], "notes": [], "trade_ids": []}
    started = time.time()
    if p["paused"]:
        res["notes"].append("Profile is paused")
    elif not force and p["market_hours_only"] and not market.is_open():
        res["notes"].append("Market closed")
    else:
        ok, reason = available()
        if not ok:
            res["notes"].append(f"Asad is not available: {reason}")
        else:
            _sell(pid, cfg, res)
            _buy(pid, cfg, p, res, started)
    db.set_kv(f"asad_last:{pid}", res)
    if res["bought"] or res["sold"] or force:
        db.log_event(pid, "agent", title(res), detail(res))
    return res


def _sell(pid, cfg, res):
    own = trading.owners(pid)
    for h in trading.portfolio(pid)["holdings"]:
        if own.get(h["symbol"]) != "asad":
            continue
        try:
            r = _evaluate(h["symbol"], cfg)
        except AgentError as e:
            res["notes"].append(f"{h['symbol']}: Asad could not re-check it ({e}); kept")
            continue
        except Exception as e:
            log.exception("asad check %s", h["symbol"])
            res["notes"].append(f"{h['symbol']}: Asad could not re-check it ({e}); kept")
            continue
        if r["verdict"] != "SELL":
            res["considered"].append({"symbol": h["symbol"], "result": f"kept: Asad says {r['verdict']}", "held": True})
            continue
        why = f"ASAD sell: {r['strategy_label']} says sell now (track-record score {r['score']:g})"
        try:
            t = trading.place_order(pid, h["symbol"], "SELL", h["shares"], "ASAD", why)
            res["trade_ids"].append(t["id"])
            res["sold"].append({"symbol": h["symbol"], "shares": t["shares"], "price": t["price"], "realized": t["realized"], "why": why})
        except trading.OrderError as e:
            res["notes"].append(f"{h['symbol']}: sell blocked ({e})")


def _buy(pid, cfg, p, res, started):
    used, n_open = invested(pid)
    remaining = cfg["budget"] - used
    slots = cfg["max_positions"] - n_open
    res.update(limit=cfg["budget"], used=round(used, 2), remaining=round(max(remaining, 0), 2))
    if remaining < 1:
        res["notes"].append(f"Asad's budget is used up (PKR {used:,.0f} of {cfg['budget']:,.0f} invested)")
        return
    if slots <= 0:
        res["notes"].append(f"Asad already holds {n_open} stocks (his maximum is {cfg['max_positions']})")
        return
    cands = _candidates(pid, cfg, p)[:cfg["shortlist"]]
    if not cands:
        res["notes"].append("No stock passed Asad's first filters (Shariah, circuit limit, cooldown, bought today, weak indicators, short history)")
        return
    picks = []
    for pre, sym, comp in cands:
        if time.time() - started > MAX_RUN_SECONDS:
            res["notes"].append("Stopped early: time limit reached; the rest are checked next time")
            break
        row = {"symbol": sym, "name": comp["name"], "pre": pre}
        try:
            r = _evaluate(sym, cfg)
        except AgentError as e:
            row["result"] = f"could not check: {e}"
            res["considered"].append(row)
            continue
        except Exception as e:
            log.exception("asad check %s", sym)
            row["result"] = f"could not check: {e}"
            res["considered"].append(row)
            continue
        row.update(verdict=r["verdict"], score=r["score"])
        if r["verdict"] != "BUY":
            row["result"] = f"Asad says {r['verdict']}"
        elif r["score"] < cfg["min_score"]:
            row["result"] = f"track-record score {r['score']:g} is below {cfg['min_score']:g}"
        else:
            row["result"] = "qualified"
            picks.append((r["score"], sym, comp, r))
        res["considered"].append(row)
    picks.sort(key=lambda x: x[0], reverse=True)
    sc_cfg = scanner.get_cfg(pid)               # horizons, caps and plan numbers are shared with Auto-buy: one pipeline
    allowed, kept = pipeline.allowed_horizons(sc_cfg), []
    for item in picks:
        hz = horizon.classify(item[1], comp=item[2], cfg=sc_cfg)
        if hz["horizon"] in allowed:
            kept.append(item + (hz,))
        else:
            res["notes"].append(f"{item[1]}: {horizon.HORIZONS[hz['horizon']]['label']} is not switched on for the auto-trader")
    picks = kept[:slots]
    if not picks:
        if cands:
            res["notes"].append("Asad found no stock whose rule says buy now with a good enough track record")
        return
    equity = trading.portfolio(pid)["scorecard"]["equity"]
    fee_mult = 1 + charges.all_in_rate()
    per = min(remaining / len(picks), equity * p["max_alloc_pct"] / 100.0)
    exp = pipeline.exposure(pid)
    for sc, sym, comp, r, hz in picks:
        cash = trading.get_profile(pid)["cash_p"] / 100.0
        spend = min(per, cash, remaining)
        spend, cap_note = pipeline.fit_spend(pid, comp, spend, pipeline.cap_base(pid, cfg["budget"]), sc_cfg, exp)
        shares = charges.fit_shares(int(spend / ((comp["price_p"] / 100.0) * fee_mult)), comp["price_p"], int(round(cash * 100)))
        if shares < 1:
            res["notes"].append(f"{sym}: " + (cap_note or f"share price is above the amount available for it (PKR {spend:,.0f})"))
            continue
        why = f"ASAD buy: {r['strategy_label']} says buy now (track-record score {sc:g}, {r['rating']})"
        try:
            t, pl = pipeline.buy(pid, sym, comp, shares, "ASAD", why, sc_cfg, hz)
            res["trade_ids"].append(t["id"])
            res["bought"].append({"symbol": sym, "shares": t["shares"], "price": t["price"], "score": sc, "horizon": hz["horizon"],
                                  "target": pl["target"], "stop": pl["stop"], "amount": round(t["shares"] * t["price"], 2), "why": why})
            remaining -= t["shares"] * t["price"] * fee_mult
            pipeline.bought(exp, comp, t["shares"] * t["price"])
        except trading.OrderError as e:
            res["notes"].append(f"{sym}: buy blocked ({e})")


# ---------------------------------------------------------------- text for the Timeline and WhatsApp
def title(res):
    b, s = len(res["bought"]), len(res["sold"])
    if not b and not s:
        return "Asad checked the market: no trades"
    return "Asad: " + ", ".join(x for x in (f"bought {b}" if b else "", f"sold {s}" if s else "") if x)


def detail(res):
    kids = []
    for b in res["bought"]:
        kids.append({"t": f"Bought {b['shares']:,} {b['symbol']} at PKR {b['price']:,.2f}: {b['why']}", "k": "buy"})
    for x in res["sold"]:
        kids.append({"t": f"Sold {x['shares']:,} {x['symbol']} at PKR {x['price']:,.2f}: {x['why']}", "k": "sell"})
    for c in res["considered"][:10]:
        kids.append({"t": f"{c['symbol']}: {c['result']}", "k": "ok" if c.get("held") or c["result"] == "qualified" else "skip"})
    for n in res["notes"][:4]:
        kids.append({"t": n, "k": "info"})
    return {"children": kids, "trade_ids": res["trade_ids"]}


def actions(res):
    return ([f"BOUGHT {b['shares']} {b['symbol']} @ {b['price']:,.2f} - ASAD (score {b['score']:g})" for b in res["bought"]]
            + [f"SOLD {x['shares']} {x['symbol']} @ {x['price']:,.2f} - ASAD sell" for x in res["sold"]])


# ---------------------------------------------------------------- what the page shows
def managers(pid, holdings=None):
    """Who manages how much of the profile, and how each manager's budget is used."""
    from . import gemini_trader
    pf = trading.portfolio(pid) if holdings is None else holdings
    hs, sc = pf["holdings"], pf["scorecard"]
    out = {k: {"count": 0, "cost": 0.0, "value": 0.0} for k in ("auto", "asad", "gemini", "manual")}
    for h in hs:
        m = out.get(h.get("owner") or "auto", out["auto"])
        m["count"] += 1
        m["cost"] = round(m["cost"] + h["cost"], 2)
        m["value"] = round(m["value"] + h["value"], 2)
    a, s, g = scanner.get_cfg(pid), get_cfg(pid), gemini_trader.get_cfg(pid)
    out["auto"].update(on=bool(a["on"]), budget=a["budget"], max_positions=a["max_positions"])
    out["asad"].update(on=bool(s["on"]), budget=s["budget"], max_positions=s["max_positions"])
    out["gemini"].update(on=bool(g["on"]), budget=g["budget"], max_positions=g["max_positions"])
    eq = sc["equity"]
    assigned = (a["budget"] if a["on"] else 0.0) + (s["budget"] if s["on"] else 0.0) + (g["budget"] if g["on"] else 0.0)
    out["equity"] = eq
    out["cash"] = sc["available_cash"]
    out["unassigned"] = round(max(eq - assigned, 0.0), 2)
    return out


def state(pid):
    ok, reason = available()
    last = db.get_kv(f"asad_last:{pid}", None)
    used, n = invested(pid)
    return {"config": get_cfg(pid), "available": ok, "reason": reason, "used": round(used, 2), "positions": n,
            "running": pid in _running, "last": last, "managers": managers(pid)}
