"""Agent watch: an optional agent keeps an eye on the stocks you hold.

The user picks the scope: nothing, the whole portfolio (every stock held now and any bought later), or only chosen
stocks. The agent reviews each stock in the background and the opinions are shown next to the holdings. A review is
advice only: it never places an order, and a "concern" shows up in the Timeline and the alert box so the user decides.
"""
import logging
import threading
import time
from . import AgentError, get as get_agent, list_agents
from .. import db, health
from ..util import iso, age_minutes, safe_symbol

log = logging.getLogger("psx.agentwatch")
MODES = ("off", "portfolio", "selected")
REVIEW_EVERY_MIN = 12 * 60        # an automatic review when the last one is older than this
MAX_REVIEW_SECONDS = 600          # one review stops here; the next one carries on with what is still missing
MAX_SYMBOLS = 60
DEFAULT_CFG = {"mode": "off", "agent": "pybroker", "symbols": [], "strategy": "auto", "stop_loss_pct": 5.0}
_running = set()
_lock = threading.Lock()


def stance(verdict):
    """What an agent verdict means for a stock you already hold."""
    if verdict in ("BUY", "HOLD"):
        return "supports"
    if verdict == "SELL":
        return "concern"
    return "neutral"


# ---------------------------------------------------------------- config
def get_config(pid):
    cfg = dict(DEFAULT_CFG)
    cfg.update(db.get_kv(f"agentwatch:{pid}", {}) or {})
    return cfg


def set_config(pid, raw):
    cfg = get_config(pid)
    if "mode" in raw:
        if raw["mode"] not in MODES:
            raise ValueError("Choose off, whole portfolio or selected stocks")
        cfg["mode"] = raw["mode"]
    if "agent" in raw:
        ids = {a["id"] for a in list_agents()}
        if raw["agent"] not in ids:
            raise ValueError("Unknown agent")
        cfg["agent"] = raw["agent"]
    if "symbols" in raw:
        syms = raw["symbols"]
        if not isinstance(syms, list) or len(syms) > MAX_SYMBOLS:
            raise ValueError(f"Pick at most {MAX_SYMBOLS} stocks")
        cfg["symbols"] = sorted({safe_symbol(s) for s in syms})
    if "strategy" in raw:
        cfg["strategy"] = raw["strategy"] or "auto"
    if "stop_loss_pct" in raw:
        v = float(raw["stop_loss_pct"])
        if not 0.5 <= v <= 50:
            raise ValueError("Stop loss must be between 0.5 and 50 percent")
        cfg["stop_loss_pct"] = v
    if cfg["mode"] != "off":
        a = next(x for x in list_agents() if x["id"] == cfg["agent"])
        if not a["available"]:
            raise ValueError(f"{a['name']} is not installed: {a['reason']}")
    if cfg["mode"] == "selected" and not cfg["symbols"]:
        raise ValueError("Tick at least one stock, or choose the whole portfolio")
    before = db.get_kv(f"agentwatch:{pid}", None)
    db.set_kv(f"agentwatch:{pid}", cfg)
    if before != cfg:
        label = {"off": "turned off", "portfolio": "watching the whole portfolio",
                 "selected": f"watching {len(cfg['symbols'])} chosen stock(s)"}[cfg["mode"]]
        db.log_event(pid, "user", f"Agent watch: {label}" + ("" if cfg["mode"] == "off" else f" ({get_agent(cfg['agent']).name})"))
    return cfg


def held(pid):
    return [r["symbol"] for r in db.rows("SELECT symbol FROM holdings WHERE profile_id=? ORDER BY symbol", (pid,))]


def scope(pid, cfg=None):
    cfg = cfg or get_config(pid)
    h = held(pid)
    if cfg["mode"] == "portfolio":
        return h
    if cfg["mode"] == "selected":
        return [s for s in h if s in set(cfg["symbols"])]
    return []


# ---------------------------------------------------------------- results
def results(pid):
    return db.get_kv(f"agentwatch_res:{pid}", None) or {"ts": None, "agent": None, "items": {}}


def state(pid):
    return db.get_kv(f"agentwatch_state:{pid}", {}) or {}


def light(pid):
    """Small summary for the Holdings table: is a watch on, and the latest opinion per stock still held."""
    cfg, res = get_config(pid), results(pid)
    held_now = set(held(pid))
    on = scope(pid, cfg) if cfg["mode"] != "off" else []
    return {"mode": cfg["mode"], "agent": cfg["agent"], "ts": res.get("ts"), "scope": on,
            "items": {s: v for s, v in res["items"].items() if s in held_now and s in on}}


def _item(r):
    return {"verdict": r["verdict"], "stance": stance(r["verdict"]), "score": r["score"], "rating": r["rating"],
            "meaning": r["meaning"], "strategy_label": r["strategy_label"], "reasons": r["reasons"][:4],
            "asof": r["asof"], "error": None}


def _review(pid, force):
    cfg = get_config(pid)
    syms = scope(pid, cfg)
    agent = get_agent(cfg["agent"])
    prev = results(pid)["items"]
    items, t0 = {}, time.time()
    db.set_kv(f"agentwatch_state:{pid}", {"running": True, "started": iso(), "done": 0, "total": len(syms)})
    flagged = []
    for i, sym in enumerate(syms, 1):
        if time.time() - t0 > MAX_REVIEW_SECONDS:
            items[sym] = prev.get(sym) or {"verdict": None, "stance": "unknown", "error": "Not reviewed yet: the time limit was reached, the next review continues"}
        else:
            try:
                r = agent.evaluate(sym, strategy=cfg["strategy"], stop_loss_pct=cfg["stop_loss_pct"], force=force)
                items[sym] = _item(r)
            except AgentError as e:
                items[sym] = {"verdict": None, "stance": "unknown", "error": str(e), "asof": iso()}
            except Exception as e:       # a bug or a bad data file for one stock must not stop the others
                log.exception("agent review %s", sym)
                items[sym] = {"verdict": None, "stance": "unknown", "error": f"Unexpected problem: {e}", "asof": iso()}
        old = (prev.get(sym) or {}).get("stance")
        if items[sym]["stance"] == "concern" and old != "concern":
            flagged.append((sym, items[sym]))
        db.set_kv(f"agentwatch_state:{pid}", {"running": True, "started": iso(), "done": i, "total": len(syms)})
    db.set_kv(f"agentwatch_res:{pid}", {"ts": iso(), "agent": cfg["agent"], "items": items})
    for sym, it in flagged:
        db.log_event(pid, "agent", f"{agent.name} flags {sym}: needs your attention",
                     {"children": [{"t": it["meaning"][0].upper() + it["meaning"][1:], "k": "warn"}]
                      + [{"t": x, "k": "info"} for x in it["reasons"][:3]]})
    counts = {k: sum(1 for v in items.values() if v["stance"] == k) for k in ("supports", "neutral", "concern", "unknown")}
    if syms and (not prev or flagged):
        db.log_event(pid, "agent", f"{agent.name} reviewed {len(syms)} stock(s): {counts['supports']} supportive, "
                     f"{counts['neutral']} neutral, {counts['concern']} with a concern" + (f", {counts['unknown']} could not be checked" if counts["unknown"] else ""),
                     {"children": [{"t": "This review is advice only. Asad trades only with the budget you give him.", "k": "info"}]})
    db.set_kv(f"agentwatch_state:{pid}", {"running": False, "finished": iso(), "done": len(syms), "total": len(syms)})


def start(pid, force=False):
    """Run a review in the background. Returns False when one is already running."""
    cfg = get_config(pid)
    if cfg["mode"] == "off":
        raise ValueError("Choose whole portfolio or selected stocks first, and save")
    if not scope(pid, cfg):
        raise ValueError("There is nothing to review: no matching stocks are held")
    with _lock:
        if pid in _running:
            return False
        _running.add(pid)

    def work():
        try:
            _review(pid, force)
        except Exception as e:
            log.exception("agent review failed")
            db.set_kv(f"agentwatch_state:{pid}", {"running": False, "finished": iso(), "error": str(e)})
        finally:
            with _lock:
                _running.discard(pid)
    threading.Thread(target=work, daemon=True, name=f"agentwatch-{pid}").start()
    return True


def review_due():
    """Called every minute by the scheduler: start a review for profiles whose watch is on and whose last review is old."""
    for r in db.rows("SELECT id FROM profiles"):
        pid = r["id"]
        cfg = get_config(pid)
        if cfg["mode"] == "off" or pid in _running or not scope(pid, cfg):
            continue
        res = results(pid)
        covered = set(res["items"])
        missing = [s for s in scope(pid, cfg) if s not in covered]
        age = age_minutes(res.get("ts"))
        if missing or age is None or age > REVIEW_EVERY_MIN:
            try:
                start(pid)
            except ValueError:
                pass


# ---------------------------------------------------------------- the page and the alert box
def overview(pid, holdings):
    """Everything the Agents page needs. `holdings` come from trading.portfolio() + risk.annotate()."""
    cfg, res, st = get_config(pid), results(pid), state(pid)
    on = set(scope(pid, cfg))
    rows = []
    for h in holdings:
        rows.append({"symbol": h["symbol"], "name": h.get("name"), "value": h["value"], "weight_pct": h.get("weight_pct"),
                     "risk": h.get("risk"), "risk_label": h.get("risk_label"),
                     "selected": h["symbol"] in set(cfg["symbols"]), "watched": h["symbol"] in on,
                     "result": res["items"].get(h["symbol"])})
    return {"config": cfg, "agents": list_agents(), "state": {**st, "running": pid in _running or bool(st.get("running"))},
            "last_review": res.get("ts"), "holdings": rows, "scope_count": len(on)}


def alerts(pid):
    cfg = get_config(pid)
    if cfg["mode"] == "off":
        return []
    out = []
    a = next((x for x in list_agents() if x["id"] == cfg["agent"]), None)
    name = a["name"] if a else cfg["agent"]
    if not a or not a["available"]:
        out.append(health._alert("agent_missing", "warn", f"{name} is switched on but not available",
                                 (a or {}).get("reason", "Unknown agent"),
                                 f"{name} cannot review or trade your stocks until this is fixed.",
                                 "Open Autopilot Settings, then Agents, and follow the install steps, or turn the watch off.", tab="auto:agents"))
        return out
    res = results(pid)
    bad = {s: v["error"] for s, v in res["items"].items() if v.get("error") and s in set(scope(pid, cfg))}
    if bad:
        first = next(iter(bad.items()))
        out.append(health._alert("agent_errors", "warn", f"{name} could not check {', '.join(sorted(bad))}",
                                 f"{first[0]}: {first[1]}", "These stocks have no opinion from Asad. Nothing else is affected.",
                                 "Usually a stock needs more price history. It is retried at the next review.", res.get("ts"), tab="auto:agents"))
    age = age_minutes(res.get("ts"))
    if scope(pid, cfg) and age is not None and age > 3 * REVIEW_EVERY_MIN and pid not in _running:
        out.append(health._alert("agent_stale", "warn", f"{name} has not reviewed your stocks for over a day",
                                 f"Last review: {(res.get('ts') or '')[:16].replace('T', ' ')}.",
                                 "Asad's opinions shown next to your holdings are old.", "Open Agents and press Review now.", res.get("ts"), tab="auto:agents"))
    return out
