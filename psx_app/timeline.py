"""Timeline of everything that happened in a profile: what the user did, what the autopilot decided, what the system did.
Built from the events table (with per-event detail lines) and the trades table. Trades made during an autopilot cycle
or scan are nested under that cycle, so each cycle reads as a small tree: why it ran, what it checked, what it traded.
"""
import json
from datetime import timedelta
from . import db, trading, market, scanner, universe, investing
from .util import pkr, now_pkt, parse_iso, iso

ACTOR = {"user": "you", "profile": "you", "autopilot": "autopilot", "scan": "autopilot", "alert": "system",
         "whatsapp": "system", "system": "system", "agent": "system", "priceorder": "you"}
TRADE_ACTOR = {"MANUAL": "you", "AUTOPILOT": "autopilot", "GUARDRAIL": "guardrail", "ASAD": "autopilot"}


def _trade_node(t):
    d = {"id": f"t{t['id']}", "ts": t["ts"], "actor": TRADE_ACTOR.get(t["source"], "system"), "kind": "trade",
         "tone": "buy" if t["side"] == "BUY" else "sell",
         "trade": {"side": t["side"], "symbol": t["symbol"], "shares": t["shares"], "price": pkr(t["price_p"]),
                   "amount": round(pkr(t["price_p"]) * t["shares"], 2), "fee": pkr(t["fee_p"]), "source": t["source"],
                   "reason": t["reason"] or "", "realized": pkr(t["realized_p"]) if t["side"] == "SELL" else None}}
    verb = "Bought" if t["side"] == "BUY" else "Sold"
    d["title"] = f"{verb} {t['shares']:,} {t['symbol']} at PKR {pkr(t['price_p']):,.2f}"
    return d


def _event_node(e, trades_by_id):
    det = {}
    if e.get("detail"):
        try:
            det = json.loads(e["detail"])
        except ValueError:
            det = {}
    tone = {"alert": "warn", "autopilot": "auto", "scan": "auto", "user": "you", "profile": "you", "priceorder": "you"}.get(e["kind"], "info")
    if "needs your attention" in (e["message"] or ""):
        tone = "warn"
    node = {"id": f"e{e['id']}", "ts": e["ts"], "actor": ACTOR.get(e["kind"], "system"), "kind": e["kind"], "tone": tone,
            "title": e["message"], "children": [{"text": c.get("t", ""), "tone": c.get("k", "info")} for c in det.get("children", [])]}
    node["trades"] = [_trade_node(trades_by_id[i]) for i in det.get("trade_ids", []) if i in trades_by_id]
    node["_trade_ids"] = det.get("trade_ids", [])
    return node


def build(pid, flt="all", limit=60, before=None):
    trading.get_profile(pid)
    q_ev = "SELECT * FROM events WHERE kind<>'notice' AND (profile_id=? OR profile_id=0)"
    args = [pid]
    if before:
        q_ev += " AND ts<?"
        args.append(before)
    events = db.rows(q_ev + " ORDER BY ts DESC, id DESC LIMIT ?", (*args, limit))
    q_tr = "SELECT * FROM trades WHERE profile_id=?"
    targs = [pid]
    if before:
        q_tr += " AND ts<?"
        targs.append(before)
    trades = db.rows(q_tr + " ORDER BY ts DESC, id DESC LIMIT ?", (*targs, limit * 3))
    by_id = {t["id"]: t for t in trades}
    # trades referenced by events outside the fetched window
    need = set()
    for e in events:
        if e.get("detail"):
            try:
                need |= {i for i in json.loads(e["detail"]).get("trade_ids", []) if i not in by_id}
            except ValueError:
                pass
    if need:
        for t in db.rows("SELECT * FROM trades WHERE profile_id=? AND id IN (%s)" % ",".join("?" * len(need)), (pid, *need)):
            by_id[t["id"]] = t
    nodes = [_event_node(e, by_id) for e in events]
    nested = {i for n in nodes for i in n["_trade_ids"]}
    nodes += [_trade_node(t) for t in trades if t["id"] not in nested]
    for n in nodes:
        n.pop("_trade_ids", None)
    nodes.sort(key=lambda n: (n["ts"], n["id"]), reverse=True)
    nodes = nodes[:limit]
    if flt == "you":
        nodes = [n for n in nodes if n["actor"] == "you"]
    elif flt == "autopilot":
        nodes = [n for n in nodes if n["actor"] in ("autopilot", "guardrail")]
    elif flt == "system":
        nodes = [n for n in nodes if n["actor"] == "system"]
    elif flt == "trades":
        flat = []
        for n in nodes:
            flat += n.get("trades", []) if n["kind"] != "trade" else [n]
        nodes = sorted(flat, key=lambda n: n["ts"], reverse=True)
    return {"nodes": nodes, "next_before": nodes[-1]["ts"] if len(nodes) >= limit else None}


def now_status(pid):
    """The 'right now' panel: what is switched on, what is running, what happens next."""
    p = trading.get_profile(pid)
    cfg = scanner.get_cfg(pid)
    pf = trading.portfolio(pid)
    sc = pf["scorecard"]
    is_open = market.is_open()
    now = now_pkt()
    nxt = parse_iso(p["next_run"]) if p["next_run"] else None
    nopen = None if is_open else market.next_open(now)
    scan = scanner.state(pid)
    cycling = False
    try:
        from . import scheduler
        cycling = pid in scheduler._cycling
    except Exception:
        pass
    if p["paused"]:
        head, tone = "Paused. The autopilot will not trade; you can still place manual orders.", "warn"
    elif not p["autopilot_on"]:
        head, tone = "Autopilot is OFF. Nothing happens automatically for this profile.", "mut"
    elif cycling or scan["running"]:
        head, tone = "Working now: the autopilot is checking your positions" + (" and scanning for stocks to buy." if scan["running"] else "."), "ok"
    elif p["market_hours_only"] and not is_open:
        head, tone = ("Autopilot is ON and waiting for the market to open"
                      + (f" ({nopen.strftime('%a %d %b, %H:%M')})." if nopen else "."), "ok")
    else:
        head, tone = ("Autopilot is ON" + (f". Next check around {nxt.strftime('%H:%M')}." if nxt and nxt > now else ". Checking at the next minute."), "ok")
    status = universe.status()
    b = investing.blocked_until()
    show_inv = bool(db.get_setting("show_investing_warnings"))
    return {
        "headline": head, "tone": tone, "profile": p["name"],
        "market_open": is_open, "next_open": iso(nopen) if nopen else None,
        "autopilot_on": bool(p["autopilot_on"]), "paused": bool(p["paused"]), "auto_buy": bool(cfg["on"]), "auto_sell": bool(cfg["auto_sell"]),
        "manage_manual": bool(p["manage_manual"]), "interval_min": p["interval_min"], "last_run": p["last_run"], "next_run": p["next_run"],
        "positions": len(pf["holdings"]), "cash": sc["available_cash"], "equity": sc["equity"], "invested": sc["total_invested"],
        "overall_pl": sc["overall_pl"], "overall_pl_pct": sc["overall_pl_pct"],
        "scan": {"limit": cfg["budget"], "used": scan["used"], "open_positions": scan["open_positions"], "running": scan["running"],
                 "last": (scan["last"] or {}).get("ts")},
        "data": {"companies": db.row("SELECT COUNT(*) n FROM companies")["n"], "last_quotes": db.get_kv("last_quotes_at"),
                 "discovery": status.get("message"), "investing_blocked": bool(show_inv and b and investing.is_blocked())},
    }
