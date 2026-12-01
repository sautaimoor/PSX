"""JSON API for a mobile app (/api/m/v1/...), secured with revocable bearer tokens.

The dashboard issues tokens (Mobile API page). A "read" token can only read data. A "trade" token may also place simulated
BUY/SELL orders, and nothing else: it can never change settings, touch other tokens or reach the dashboard's own endpoints.
Orders need a client_id so a retry after a dropped connection can never trade twice. Tokens are stored as SHA-256 hashes,
so the server cannot show them again after creation.
"""
import hashlib
import json
import re
import secrets
import time
from flask import jsonify, request
from . import db, trading, timeline, ledger, universe, scanner, signals
from .util import iso, pkr, parse_iso, now_pkt, safe_symbol

API_VERSION = 1
MAX_TOKENS = 10
MAX_FAILS, LOCK_SECONDS = 10, 15 * 60
SCOPES = ("read", "trade")
ORDERS_PER_MINUTE = 20
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_\-]{8,64}")
_fails = {}
_order_times = {}


def _hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def create_token(name, scope="read"):
    name = (name or "").strip()[:40]
    if scope not in SCOPES:
        raise trading.OrderError("Token type must be 'read' (view only) or 'trade' (view and place orders)")
    if not name:
        raise trading.OrderError("Give the token a name, for example 'My phone'")
    if db.row("SELECT COUNT(*) n FROM api_tokens WHERE revoked=0")["n"] >= MAX_TOKENS:
        raise trading.OrderError(f"At most {MAX_TOKENS} active tokens. Revoke one first")
    tok = "psx_" + secrets.token_urlsafe(32)
    with db.tx() as c:
        cur = c.execute("INSERT INTO api_tokens(name,token_hash,prefix,created,scope) VALUES(?,?,?,?,?)", (name, _hash(tok), tok[:8], iso(), scope))
    db.log_event(0, "system", f"Mobile app token created: {name} ({scope})")
    return {"id": cur.lastrowid, "name": name, "scope": scope, "token": tok}


def list_tokens():
    return db.rows("SELECT id,name,prefix,created,last_used,revoked,COALESCE(scope,'read') scope FROM api_tokens ORDER BY id DESC")


def revoke_token(tid):
    r = db.row("SELECT name FROM api_tokens WHERE id=?", (tid,))
    if not r:
        raise trading.OrderError("Token not found")
    with db.tx() as c:
        c.execute("UPDATE api_tokens SET revoked=1 WHERE id=?", (tid,))
    db.log_event(0, "system", f"Mobile app token revoked: {r['name']}")


def verify(tok):
    if not tok or not tok.startswith("psx_") or len(tok) > 100:
        return None
    r = db.row("SELECT * FROM api_tokens WHERE token_hash=? AND revoked=0", (_hash(tok),))
    if r and (not r["last_used"] or (now_pkt() - parse_iso(r["last_used"])).total_seconds() > 60):
        with db.tx() as c:
            c.execute("UPDATE api_tokens SET last_used=? WHERE id=?", (iso(), r["id"]))
    return r


# ---------------- data builders ----------------
def profile_detail(pid):
    p = trading.get_profile(pid)
    cfg = scanner.get_cfg(pid)
    sc = trading.portfolio(pid)["scorecard"]
    return {"id": p["id"], "name": p["name"], "start_cash": pkr(p["start_cash_p"]), "cash": pkr(p["cash_p"]), "equity": sc["equity"],
            "overall_pl": sc["overall_pl"], "overall_pl_pct": sc["overall_pl_pct"], "shariah_only": bool(p["shariah_only"]),
            "paused": bool(p["paused"]), "created": p["created"],
            "autopilot": {"on": bool(p["autopilot_on"]), "interval_min": p["interval_min"], "market_hours_only": bool(p["market_hours_only"]),
                          "manage_manual": bool(p["manage_manual"]), "last_run": p["last_run"], "next_run": p["next_run"]},
            "limits": {"max_profit_pct": p["max_profit_pct"], "max_loss_pct": p["max_loss_pct"], "max_alloc_pct": p["max_alloc_pct"],
                       "keep_if_strong": bool(p["keep_if_strong"]), "trail_pct": p["trail_pct"]},
            "auto_buy": {"on": bool(cfg["on"]), "auto_sell": bool(cfg["auto_sell"]), "budget": cfg["budget"], "max_positions": cfg["max_positions"],
                         "risk": cfg["risk"]},
            "whatsapp_on": bool(p["whatsapp_on"])}


def stocks(q="", limit=20):
    q = (q or "").strip().lower()[:40]
    rows = db.rows("SELECT symbol,name,sector,price_p,change_pct,volume,tier,shariah FROM companies WHERE price_p>0 ORDER BY symbol")
    out = []
    for c in rows:
        if q and q not in c["symbol"].lower() and q not in (c["name"] or "").lower():
            continue
        out.append({"symbol": c["symbol"], "name": c["name"], "sector": c["sector"], "price": pkr(c["price_p"]), "change_pct": c["change_pct"],
                    "volume": c["volume"], "risk_tier": c["tier"], "shariah": c["shariah"]})
    out.sort(key=lambda x: (not x["symbol"].lower().startswith(q), x["symbol"]) if q else (x["symbol"],))
    return {"stocks": out[:limit], "total": len(out)}


def stock(symbol):
    symbol = safe_symbol(symbol)
    c = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if not c:
        raise ValueError(f"{symbol} is not in the discovered universe")
    sig = signals.best(symbol) or {}
    return {"symbol": symbol, "name": c["name"], "sector": c["sector"], "price": pkr(c["price_p"]), "change_pct": c["change_pct"],
            "volume": c["volume"], "risk_tier": c["tier"], "shariah": c["shariah"], "volatility_pct": c["volatility"], "price_time": c["quote_updated"],
            "verdict": sig.get("verdict"), "verdict_source": sig.get("source"), "rsi": sig.get("rsi"), "macd": sig.get("macd"),
            "ma_buy": sig.get("ma_buy"), "ma_sell": sig.get("ma_sell")}


def preview_order(pid, symbol, side, shares):
    """What an order would do, with no side effects. `ok` says whether placing it right now would be accepted."""
    symbol, side = safe_symbol(symbol), (side or "").upper()
    try:
        shares = int(shares)
    except (TypeError, ValueError):
        raise ValueError("shares must be a whole number")
    if side not in ("BUY", "SELL") or shares <= 0:
        raise ValueError("side must be BUY or SELL and shares a positive number")
    p = trading.get_profile(pid)
    c = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if not c:
        raise ValueError(f"{symbol} is not in the discovered universe")
    h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol))
    price = c["price_p"] or 0
    gross = shares * price
    fee = int(round(gross * db.get_setting("fee_bps") / 10000.0))
    problems = []
    if not price:
        problems.append(f"No price available for {symbol}")
    if side == "BUY":
        total = gross + fee
        cash_after = p["cash_p"] - total
        if p["shariah_only"] and c["shariah"] != "Islamic":
            problems.append(f"{symbol} is not confirmed Shariah-compliant and this profile is Shariah-only")
        if c["change_pct"] is not None and c["change_pct"] >= trading.CIRCUIT_PCT:
            problems.append(f"{symbol} is at its upper circuit limit; buy orders can't fill")
        if total > p["cash_p"]:
            problems.append(f"Not enough cash: need PKR {total / 100:,.2f}, have PKR {p['cash_p'] / 100:,.2f}")
        max_shares = int(p["cash_p"] / (price * (1 + db.get_setting("fee_bps") / 10000.0))) if price else 0
    else:
        total = gross - fee
        cash_after = p["cash_p"] + total
        if not h or h["shares"] < shares:
            problems.append(f"You hold {h['shares'] if h else 0} shares of {symbol}")
        if c["change_pct"] is not None and c["change_pct"] <= -trading.CIRCUIT_PCT:
            problems.append(f"{symbol} is at its lower circuit limit; sell orders can't fill")
        max_shares = h["shares"] if h else 0
    return {"profile_id": pid, "symbol": symbol, "name": c["name"], "side": side, "shares": shares, "price": pkr(price), "gross": pkr(gross),
            "fee": pkr(fee), "total": pkr(total), "cash_before": pkr(p["cash_p"]), "cash_after": pkr(cash_after),
            "held_shares": h["shares"] if h else 0, "max_shares": max_shares, "ok": not problems, "problems": problems, "price_time": c["quote_updated"]}


def place(pid, token, body):
    """Place one simulated order for a trade token. Replays the stored answer when the same client_id comes again."""
    cid = str(body.get("client_id") or "")
    if not CLIENT_ID_RE.fullmatch(cid):
        raise ValueError("client_id is required: 8-64 letters, digits, - or _. Make a new one for each order and reuse it only to retry that same order")
    side = str(body.get("side") or "").upper()
    symbol = safe_symbol(body.get("symbol"))
    try:
        shares = int(body.get("shares"))
    except (TypeError, ValueError):
        raise ValueError("shares must be a whole number")
    payload = json.dumps({"p": pid, "side": side, "symbol": symbol, "shares": shares}, sort_keys=True)
    with db.tx() as c:                                                           # reserve the id first: a crash can never lead to a second trade
        got = c.execute("INSERT OR IGNORE INTO api_orders(token_id,client_id,profile_id,payload,response,ts) VALUES(?,?,?,?,NULL,?)",
                        (token["id"], cid, pid, payload, iso())).rowcount
    if not got:
        prior = db.row("SELECT * FROM api_orders WHERE token_id=? AND client_id=?", (token["id"], cid))
        if prior["payload"] != payload:
            raise ValueError("This client_id was already used for a different order. Use a new client_id for a new order")
        if not prior["response"]:
            raise ValueError("This order was received but its result was not saved. Check /trades before sending it again, and use a new client_id")
        return {**json.loads(prior["response"]), "replayed": True}
    now = time.time()
    recent = [t for t in _order_times.get(token["id"], []) if now - t < 60]
    try:
        if len(recent) >= ORDERS_PER_MINUTE:
            raise ValueError(f"Too many orders: at most {ORDERS_PER_MINUTE} per minute per token")
        _order_times[token["id"]] = recent + [now]
        t = trading.place_order(pid, symbol, side, shares, "MANUAL", f"Mobile app: {token['name']}")
    except Exception:
        with db.tx() as c:
            c.execute("DELETE FROM api_orders WHERE token_id=? AND client_id=?", (token["id"], cid))   # nothing was traded: the id can be reused
        raise
    pf = trading.portfolio(pid)
    h = next((x for x in pf["holdings"] if x["symbol"] == symbol), None)
    resp = {"order": t, "cash": pf["scorecard"]["available_cash"], "holding": h, "replayed": False}
    with db.tx() as c:
        c.execute("UPDATE api_orders SET response=? WHERE token_id=? AND client_id=?", (json.dumps(resp), token["id"], cid))
    db.log_event(pid, "user", f"Mobile order ({token['name']}): {side} {shares:,} {symbol} @ PKR {t['price']:,.2f}")
    return resp
def profiles_summary():
    out = []
    for p in trading.list_profiles():
        sc = trading.portfolio(p["id"])
        cfg = scanner.get_cfg(p["id"])
        out.append({"id": p["id"], "name": p["name"], "equity": sc["scorecard"]["equity"], "cash": sc["scorecard"]["available_cash"],
                    "invested": sc["scorecard"]["total_invested"], "overall_pl": sc["scorecard"]["overall_pl"],
                    "overall_pl_pct": sc["scorecard"]["overall_pl_pct"], "positions": len(sc["holdings"]),
                    "paused": bool(p["paused"]), "autopilot_on": bool(p["autopilot_on"]),
                    "auto_buy": bool(cfg["on"]), "auto_sell": bool(cfg["auto_sell"])})
    return out


def dashboard(pid):
    pf = trading.portfolio(pid)
    return {"profile": {"id": pid, "name": pf["profile"]["name"]}, "scorecard": pf["scorecard"], "status": timeline.now_status(pid),
            "indices": [{k: i[k] for k in ("label", "last", "change_pct") if k in i} | {"stale": i.get("stale", False), "asof": i.get("asof")}
                        for i in universe.macro_strip()],
            "generated": iso()}


def holdings(pid):
    pf = trading.portfolio(pid)
    eq = pf["scorecard"]["equity"] or 1
    return [{**h, "weight_pct": round(h["value"] / eq * 100, 2)} for h in pf["holdings"]]


def trades(pid, limit):
    return [{"id": t["id"], "ts": t["ts"], "symbol": t["symbol"], "side": t["side"], "shares": t["shares"], "price": t["price"],
             "fee": t["fee"], "realized": t["realized"] if t["side"] == "SELL" else None, "source": t["source"], "reason": t["reason"]}
            for t in trading.trade_history(pid, all_epochs=True, limit=limit)]


def notifications(pid=None, after=0, limit=30):
    """Feed of things worth a phone alert: autopilot trades, alerts that need a decision, and system problems.
    `cursor` is the highest event id examined - send it back as `after` next time."""
    q, args = "SELECT * FROM events WHERE id>?", [after]
    if pid:
        q += " AND (profile_id=? OR profile_id=0)"
        args.append(pid)
    order = "ASC" if after else "DESC"
    rows = db.rows(q + f" AND kind IN ('autopilot','scan','alert') ORDER BY id {order} LIMIT 400", args)
    if not after:
        rows.reverse()
    names = {p["id"]: p["name"] for p in trading.list_profiles()}
    out, cursor = [], after
    for e in rows:
        cursor = max(cursor, e["id"])
        det = json.loads(e["detail"]) if e.get("detail") else {}
        tr = []
        for i in det.get("trade_ids", []):
            t = db.row("SELECT * FROM trades WHERE id=?", (i,))
            if t:
                tr.append({"side": t["side"], "symbol": t["symbol"], "shares": t["shares"], "price": pkr(t["price_p"]),
                           "amount": round(pkr(t["price_p"]) * t["shares"], 2), "source": t["source"], "reason": t["reason"] or "",
                           "realized": pkr(t["realized_p"]) if t["side"] == "SELL" else None})
        warns = [c["t"] for c in det.get("children", []) if c.get("k") == "warn"]
        needs_you = "needs your attention" in (e["message"] or "")
        if e["kind"] == "alert":
            level, title, body = "warning", e["message"], warns or [c["t"] for c in det.get("children", [])][:3]
        elif tr:
            level = "warning" if needs_you else "trade"
            title = (f"{'Bought' if tr[0]['side'] == 'BUY' else 'Sold'} {tr[0]['shares']:,} {tr[0]['symbol']}" if len(tr) == 1
                     else f"{len(tr)} trades by the autopilot")
            body = [f"{'Bought' if t['side'] == 'BUY' else 'Sold'} {t['shares']:,} {t['symbol']} @ PKR {t['price']:,.2f}"
                    + (f" ({t['realized']:+,.2f} realised)" if t["realized"] is not None else "") + (f" - {t['reason']}" if t["reason"] else "")
                    for t in tr]
        elif needs_you:
            level, title, body = "warning", e["message"], warns[:3]
        else:
            continue
        out.append({"id": e["id"], "ts": e["ts"], "profile_id": e["profile_id"] or None, "profile": names.get(e["profile_id"]),
                    "level": level, "title": title, "body": body[:6], "trades": tr})
    return {"notifications": out[-limit:] if after else out[-limit:], "cursor": cursor}


# ---------------- the endpoint catalog (one source for the Mobile API page, OpenAPI and the tests) ----------------
BASE_PATH = "/api/m/v1"
_P = {"name": "id", "in": "path", "required": True, "desc": "Profile id from /profiles", "example": 1}
CATALOG = [
    dict(id="ping", group="Connect", method="GET", path="/ping", scope="read", title="Test the address and token",
         desc="Returns ok when the address is reachable and the token is valid. Call it first.", params=[],
         response={"ok": True, "api": 1, "time": "2026-12-01T11:30:00+05:00", "scope": "trade", "token_name": "My phone"}),
    dict(id="profiles", group="Profile", method="GET", path="/profiles", scope="read", title="My profiles",
         desc="Every profile with its money summary and switches. Use it for the profile picker.", params=[],
         response={"profiles": [{"id": 1, "name": "Long-term PKR 1M", "equity": 1144532.68, "cash": 499198.81, "invested": 650733.63, "overall_pl": -5467.32,
                                 "overall_pl_pct": -0.48, "positions": 4, "paused": False, "autopilot_on": True, "auto_buy": False, "auto_sell": True}]}),
    dict(id="profile", group="Profile", method="GET", path="/profiles/{id}", scope="read", title="One profile in detail",
         desc="Money, risk limits, autopilot and auto-buy settings of one profile (read only).", params=[_P],
         response={"id": 1, "name": "Long-term PKR 1M", "start_cash": 1150000.0, "cash": 499198.81, "equity": 1144532.68, "overall_pl": -5467.32,
                   "overall_pl_pct": -0.48, "shariah_only": False, "paused": False, "created": "2026-11-02T10:00:00+05:00",
                   "autopilot": {"on": True, "interval_min": 60, "market_hours_only": True, "manage_manual": False, "last_run": None, "next_run": None},
                   "limits": {"max_profit_pct": 20.0, "max_loss_pct": 10.0, "max_alloc_pct": 20.0, "keep_if_strong": False, "trail_pct": 3.0},
                   "auto_buy": {"on": False, "auto_sell": True, "budget": 0.0, "max_positions": 5, "risk": "balanced"}, "whatsapp_on": False}),
    dict(id="dashboard", group="Dashboard", method="GET", path="/profiles/{id}/dashboard", scope="read", title="Dashboard",
         desc="The four dashboard cards (invested, cash, profit, loss), the autopilot status line and the market indices.", params=[_P],
         response={"profile": {"id": 1, "name": "Long-term PKR 1M"}, "scorecard": {"total_invested": 650733.63, "available_cash": 499198.81, "equity": 1144532.68},
                   "status": {"headline": "Market open", "market_open": True}, "indices": [{"label": "KSE-100", "last": 177417.71, "change_pct": 0.38, "stale": False, "asof": None}],
                   "generated": "2026-12-01T11:30:00+05:00"}),
    dict(id="holdings", group="Dashboard", method="GET", path="/profiles/{id}/holdings", scope="read", title="Holdings",
         desc="Open positions with price, profit/loss, verdict and weight in the portfolio. owner says who manages each one: manual (you), auto (Auto-buy) or asad (the Asad agent).", params=[_P],
         response={"holdings": [{"symbol": "EFERT", "name": "Engro Fertilizers", "shares": 1000, "avg_cost": 220.07, "cost": 220070.0, "price": 224.5, "value": 224500.0,
                                 "pl": 4430.0, "pl_pct": 2.01, "change_pct": 0.8, "shariah": "Islamic", "verdict": "BUY", "signal_source": "investing",
                                 "signal_ts": "2026-12-01T11:20:00+05:00", "rsi": 58.2, "macd": 1.1, "ma_buy": 9, "ma_sell": 3, "weight_pct": 19.6, "manual_lock": 1, "owner": "manual"}]}),
    dict(id="trades", group="Dashboard", method="GET", path="/profiles/{id}/trades", scope="read", title="Trade history",
         desc="Newest first. source is MANUAL, AUTOPILOT, GUARDRAIL or ASAD (the Asad agent).",
         params=[_P, {"name": "limit", "in": "query", "required": False, "desc": "1-200, default 50", "example": 50}],
         response={"trades": [{"id": 12, "ts": "2026-12-01T10:15:00+05:00", "symbol": "EFERT", "side": "BUY", "shares": 1000, "price": 220.07, "fee": 330.1,
                               "realized": None, "source": "MANUAL", "reason": "Mobile app: My phone"}]}),
    dict(id="ledger", group="Dashboard", method="GET", path="/profiles/{id}/ledger", scope="read", title="Money ledger",
         desc="Every cash movement with a running balance. Page backwards with before=next_before.",
         params=[_P, {"name": "filter", "in": "query", "required": False, "desc": "all | trades | fees | cash", "example": "all"},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-500, default 100", "example": 100},
                 {"name": "before", "in": "query", "required": False, "desc": "Ledger line id to continue from", "example": 120}],
         response=None),
    dict(id="stocks", group="Buy and sell", method="GET", path="/stocks", scope="read", title="Find a stock",
         desc="Search by symbol or company name for the order screen. Without q it lists symbols alphabetically.",
         params=[{"name": "q", "in": "query", "required": False, "desc": "Part of the symbol or name", "example": "efert"},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-100, default 20", "example": 20}],
         response={"stocks": [{"symbol": "EFERT", "name": "Engro Fertilizers", "sector": "Fertilizer", "price": 224.5, "change_pct": 0.8, "volume": 1250000,
                               "risk_tier": "MEDIUM", "shariah": "Islamic"}], "total": 1}),
    dict(id="stock", group="Buy and sell", method="GET", path="/stocks/{symbol}", scope="read", title="One stock",
         desc="Price, risk tier and the latest technical verdict for one symbol.",
         params=[{"name": "symbol", "in": "path", "required": True, "desc": "PSX symbol", "example": "EFERT"}],
         response={"symbol": "EFERT", "name": "Engro Fertilizers", "sector": "Fertilizer", "price": 224.5, "change_pct": 0.8, "volume": 1250000, "risk_tier": "MEDIUM",
                   "shariah": "Islamic", "volatility_pct": 1.4, "price_time": "2026-12-01T11:25:00+05:00", "verdict": "BUY", "verdict_source": "investing",
                   "rsi": 58.2, "macd": 1.1, "ma_buy": 9, "ma_sell": 3}),
    dict(id="stock_detail", group="Buy and sell", method="GET", path="/stocks/{symbol}/detail", scope="read", title="Full stock page",
         desc="Price, performance, technical and fundamental sections: the same data as the dashboard's Stock Detail page.",
         params=[{"name": "symbol", "in": "path", "required": True, "desc": "PSX symbol", "example": "EFERT"}], response=None),
    dict(id="preview", group="Buy and sell", method="GET", path="/profiles/{id}/orders/preview", scope="read", title="Preview an order",
         desc="Shows price, fee, total and the cash left, and whether the order would be accepted right now. Nothing is traded.",
         params=[_P, {"name": "symbol", "in": "query", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                 {"name": "side", "in": "query", "required": True, "desc": "BUY or SELL", "example": "BUY"},
                 {"name": "shares", "in": "query", "required": True, "desc": "Whole number of shares", "example": 100}],
         response={"profile_id": 1, "symbol": "EFERT", "name": "Engro Fertilizers", "side": "BUY", "shares": 100, "price": 224.5, "gross": 22450.0, "fee": 33.68,
                   "total": 22483.68, "cash_before": 499198.81, "cash_after": 476715.13, "held_shares": 1000, "max_shares": 2200, "ok": True, "problems": [],
                   "price_time": "2026-12-01T11:25:00+05:00"}),
    dict(id="order", group="Buy and sell", method="POST", path="/profiles/{id}/orders", scope="trade", title="Place a BUY or SELL order",
         desc="Places one simulated order at the current price. Needs a trade token. client_id must be new for each order; send the same one only to retry "
              "that order after a dropped connection (the answer is replayed and nothing is traded twice). Orders are marked MANUAL, so autopilot leaves them "
              "alone unless the profile manages manual holdings.",
         params=[_P], body=[{"name": "side", "required": True, "desc": "BUY or SELL", "example": "BUY"},
                            {"name": "symbol", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                            {"name": "shares", "required": True, "desc": "Whole number of shares", "example": 100},
                            {"name": "client_id", "required": True, "desc": "8-64 letters, digits, - or _ (for example a UUID)", "example": "7c1f2a9e-3b4d-4e5f-8a6b-9c0d1e2f3a4b"}],
         response={"order": {"id": 13, "symbol": "EFERT", "side": "BUY", "shares": 100, "price": 224.5, "fee": 33.68, "realized": 0.0, "source": "MANUAL"},
                   "cash": 476715.13, "holding": {"symbol": "EFERT", "shares": 1100}, "replayed": False}),
    dict(id="notifications", group="Notifications", method="GET", path="/notifications", scope="read", title="Notifications",
         desc="Only things worth a phone alert: autopilot and guardrail trades, items needing your decision, system problems. First call returns the latest and a "
              "cursor; send the cursor back as after to get only newer ones. Poll every 1-5 minutes.",
         params=[{"name": "after", "in": "query", "required": False, "desc": "Cursor from the previous answer (0 or missing = latest)", "example": 123},
                 {"name": "profile_id", "in": "query", "required": False, "desc": "Only this profile (system alerts always included)", "example": 1},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-100, default 30", "example": 30}],
         response={"notifications": [{"id": 124, "ts": "2026-12-01T10:15:00+05:00", "profile_id": 1, "profile": "Long-term PKR 1M", "level": "trade",
                                      "title": "Sold 500 OGDC", "body": ["Sold 500 OGDC @ PKR 308.69 (+4,210.00 realised) - reached max profit"],
                                      "trades": [{"side": "SELL", "symbol": "OGDC", "shares": 500, "price": 308.69, "amount": 154345.0, "source": "AUTOPILOT",
                                                  "reason": "reached max profit", "realized": 4210.0}]}], "cursor": 124}),
]
BY_ID = {e["id"]: e for e in CATALOG}


def openapi(server_url="http://localhost:8501"):
    """OpenAPI 3.0 description of the catalog, for code generators and API tools (Postman, Swagger, Insomnia)."""
    paths = {}
    for e in CATALOG:
        params = [{"name": q["name"], "in": q["in"], "required": q["required"], "description": q["desc"], "schema": {"type": "string"},
                   "example": q.get("example")} for q in e["params"]]
        op = {"summary": e["title"], "description": e["desc"], "tags": [e["group"]], "operationId": e["id"],
              "security": [{"bearerAuth": []}], "parameters": params,
              "responses": {"200": {"description": "OK", "content": {"application/json": {"example": e["response"]}} if e["response"] else {}},
                            "400": {"description": "Bad input: {\"error\": \"...\"}"}, "401": {"description": "Invalid or revoked token"},
                            "429": {"description": "Locked out after too many bad tokens"}}}
        if e["scope"] == "trade":
            op["description"] += " Requires a token of type trade."
            op["responses"]["403"] = {"description": "The token is view-only"}
        if e["method"] == "POST":
            op["requestBody"] = {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": [b["name"] for b in e["body"] if b["required"]],
                                 "properties": {b["name"]: {"type": "integer" if b["name"] == "shares" else "string", "description": b["desc"], "example": b["example"]}
                                                for b in e["body"]}}}}}
        paths.setdefault(re.sub(r"\{id\}", "{id}", e["path"]), {})[e["method"].lower()] = op
    return {"openapi": "3.0.3", "info": {"title": "PSX Smart Advisor mobile API", "version": str(API_VERSION),
                                         "description": "Simulated money only. Not investment advice. Send Authorization: Bearer psx_..."},
            "servers": [{"url": server_url.rstrip("/") + BASE_PATH}],
            "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}}, "paths": paths}


# ---------------- routes ----------------
def register(app):
    def deny(msg, code):
        r = jsonify(error=msg)
        r.status_code = code
        r.headers["WWW-Authenticate"] = 'Bearer realm="psx"'
        return r

    def guarded(fn, scope="read", pass_token=False):
        def wrapper(*a, **kw):
            ip = request.remote_addr or "?"
            f = _fails.get(ip, {"n": 0, "until": 0})
            if f["until"] > time.time():
                return deny("Too many failed attempts. Try again later", 429)
            h = request.headers.get("Authorization", "")
            tok = h[7:].strip() if h.lower().startswith("bearer ") else ""
            row = verify(tok)
            if not row:
                f["n"] += 1
                if f["n"] >= MAX_FAILS:
                    f = {"n": 0, "until": time.time() + LOCK_SECONDS}
                _fails[ip] = f
                return deny("Invalid or revoked token", 401)
            _fails.pop(ip, None)
            if scope == "trade" and (row.get("scope") or "read") != "trade":
                r = jsonify(error="This token is view-only. Create a trade token on the Mobile API page to place orders")
                r.status_code = 403
                return r
            try:
                return jsonify(fn(*a, token=row, **kw) if pass_token else fn(*a, **kw))
            except (trading.OrderError, ValueError, KeyError) as e:
                return jsonify(error=str(e)), 400
        wrapper.__name__ = "m_" + fn.__name__
        return wrapper

    def lim(default=50, hi=200):
        try:
            return max(1, min(int(request.args.get("limit") or default), hi))
        except ValueError:
            raise ValueError("limit must be a number")

    def body():
        return request.get_json(silent=True) or {}

    from . import stockview
    base = BASE_PATH
    add = lambda path, fn, ep, methods=("GET",), **kw: app.add_url_rule(base + path, view_func=guarded(fn, **kw), endpoint=ep, methods=list(methods))
    add("/ping", lambda token: {"ok": True, "api": API_VERSION, "time": iso(), "scope": token.get("scope") or "read", "token_name": token["name"]}, "m_ping", pass_token=True)
    add("/profiles", lambda: {"profiles": profiles_summary()}, "m_profiles")
    add("/profiles/<int:pid>", lambda pid: profile_detail(pid), "m_profile")
    add("/profiles/<int:pid>/dashboard", lambda pid: dashboard(pid), "m_dashboard")
    add("/profiles/<int:pid>/holdings", lambda pid: {"holdings": holdings(pid)}, "m_holdings")
    add("/profiles/<int:pid>/trades", lambda pid: {"trades": trades(pid, lim())}, "m_trades")
    add("/profiles/<int:pid>/ledger", lambda pid: ledger.entries(pid, request.args.get("filter") or "all", lim(100, 500), request.args.get("before") or None), "m_ledger")
    add("/stocks", lambda: stocks(request.args.get("q"), lim(20, 100)), "m_stocks")
    add("/stocks/<symbol>", lambda symbol: stock(symbol), "m_stock")
    add("/stocks/<symbol>/detail", lambda symbol: stockview.view(safe_symbol(symbol)), "m_stock_detail")
    add("/profiles/<int:pid>/orders/preview", lambda pid: preview_order(pid, request.args.get("symbol"), request.args.get("side"), request.args.get("shares")), "m_preview")
    add("/profiles/<int:pid>/orders", lambda pid, token: place(pid, token, body()), "m_order", methods=("POST",), scope="trade", pass_token=True)
    add("/notifications", lambda: notifications(int(request.args["profile_id"]) if request.args.get("profile_id") else None,
                                                int(request.args.get("after") or 0), lim(30, 100)), "m_notifications")
    add("/openapi.json", lambda: openapi(request.host_url), "m_openapi")
