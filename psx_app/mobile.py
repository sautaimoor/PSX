"""JSON API for a mobile app (/api/m/v1/...), secured with revocable bearer tokens.

The dashboard issues tokens (Mobile API page). A "read" token can only read data. A "trade" token may also place simulated
BUY/SELL orders, and nothing else: it can never change settings, touch other tokens or reach the dashboard's own endpoints.
A "trade_manual" token (made for an outside agent) is a trade token that may only trade stocks the profile currently holds
and that are managed by hand: stocks owned by Auto-buy or by Asad, and stocks not held at all, are refused by the server.
A "trade_agent" token (for the local PSX Agent) is the same, and may also BUY a stock nobody holds, which then becomes a manual stock.
Orders need a client_id so a retry after a dropped connection can never trade twice. Tokens are stored as SHA-256 hashes,
so the server cannot show them again after creation.
"""
import hashlib
import json
import re
import secrets
import time
from flask import jsonify, request, send_file
from werkzeug.wrappers import Response as _Response
from . import charges, performance, pricealerts, uploads, db, trading, timeline, ledger, universe, scanner, signals, ranges, xmlstore, priceorders, push
from . import indicators as ind
from .util import iso, pkr, parse_iso, now_pkt, safe_symbol

API_VERSION = 1
MAX_TOKENS = 10
MAX_FAILS, LOCK_SECONDS = 10, 15 * 60
SCOPES = ("read", "trade", "trade_manual", "trade_agent")
TRADE_SCOPES = ("trade", "trade_manual", "trade_agent")
REASON_MAX = 200
HISTORY_MAX_DAYS = 1000
ORDERS_PER_MINUTE = 20
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_\-]{8,64}")
_fails = {}
_order_times = {}


def _hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def create_token(name, scope="read"):
    name = (name or "").strip()[:40]
    if scope not in SCOPES:
        raise trading.OrderError("Token type must be 'read' (view only), 'trade' (view and place orders) 'trade_manual' (place orders only on stocks you manage by hand) or 'trade_agent' (like trade_manual, and may also open a position in a stock nobody holds)")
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
                         "risk": cfg["risk"], "min_turnover": cfg["min_turnover"], "max_per_sector": cfg["max_per_sector"],
                         "max_high_risk_pct": cfg["max_high_risk_pct"], "max_sector_pct": cfg["max_sector_pct"], "horizons": cfg["horizons"],
                         "max_buys_per_day": cfg["max_buys_per_day"], "stop_after_loss_pct": cfg["stop_after_loss_pct"],
                         "max_rsi": cfg["max_rsi"], "max_gain_20d": cfg["max_gain_20d"], "max_gain_today": cfg["max_gain_today"],
                         "min_position": cfg["min_position"]},
            "whatsapp_on": bool(p["whatsapp_on"])}


def stocks(q="", limit=20, offset=0):
    q = (q or "").strip().lower()[:40]
    rows = db.rows("SELECT symbol,name,sector,price_p,change_pct,volume,tier,shariah FROM companies WHERE price_p>0 ORDER BY symbol")
    out = []
    for c in rows:
        if q and q not in c["symbol"].lower() and q not in (c["name"] or "").lower():
            continue
        out.append({"symbol": c["symbol"], "name": c["name"], "sector": c["sector"], "price": pkr(c["price_p"]), "change_pct": c["change_pct"],
                    "volume": c["volume"], "risk_tier": c["tier"], "shariah": c["shariah"]})
    out.sort(key=lambda x: (not x["symbol"].lower().startswith(q), x["symbol"]) if q else (x["symbol"],))
    return {"stocks": out[offset:offset + limit], "total": len(out), "offset": offset}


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
    ch = charges.compute(side, shares, price)
    fee = ch["total_p"]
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
        max_shares = charges.max_buy_shares(p["cash_p"], price)
    else:
        total = gross - fee
        cash_after = p["cash_p"] + total
        if not h or h["shares"] < shares:
            problems.append(f"You hold {h['shares'] if h else 0} shares of {symbol}")
        if c["change_pct"] is not None and c["change_pct"] <= -trading.CIRCUIT_PCT:
            problems.append(f"{symbol} is at its lower circuit limit; sell orders can't fill")
        max_shares = h["shares"] if h else 0
    return {"profile_id": pid, "symbol": symbol, "name": c["name"], "side": side, "shares": shares, "price": pkr(price), "gross": pkr(gross),
            "fee": pkr(fee), "charges": [{"label": i["label"], "amount": pkr(i["p"])} for i in ch["items"]], "total": pkr(total), "cash_before": pkr(p["cash_p"]), "cash_after": pkr(cash_after),
            "held_shares": h["shares"] if h else 0, "max_shares": max_shares, "ok": not problems, "problems": problems, "price_time": c["quote_updated"]}


def _check_agent_scope(token, pid, symbol, side):
    """trade_manual: only stocks held and managed by hand. trade_agent: those, plus opening a new position in a stock nobody holds."""
    scope = token.get("scope") or "read"
    if scope not in ("trade_manual", "trade_agent"):
        return
    owner = trading.owners(pid).get(symbol)
    if owner == "manual" or (owner is None and scope == "trade_agent" and side == "BUY"):
        return
    raise ValueError(f"This token may only trade stocks you manage by hand. {symbol} is "
                     + {"asad": "managed by Asad", "auto": "managed by Auto-buy"}.get(owner, "not held in this profile"))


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
    reason = re.sub(r"\s+", " ", str(body.get("reason") or "")).strip()[:REASON_MAX]
    _check_agent_scope(token, pid, symbol, side)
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
        t = trading.place_order(pid, symbol, side, shares, "MANUAL", f"Mobile app: {token['name']}" + (f" - {reason}" if reason else ""))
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


OWNERS = ("manual", "auto", "asad")


def _owner_arg(owner):
    owner = (owner or "").strip().lower() or None
    if owner and owner not in OWNERS:
        raise ValueError("owner must be manual, auto or asad")
    return owner


def holdings(pid, owner=None):
    owner = _owner_arg(owner)
    pf = trading.portfolio(pid)
    eq = pf["scorecard"]["equity"] or 1
    return [{**h, "weight_pct": round(h["value"] / eq * 100, 2)} for h in pf["holdings"] if not owner or h["owner"] == owner]


def day_range(pid, owner=None):
    """Today's PSX circuit limits and day range for the profile's holdings (optionally only one manager's)."""
    owner = _owner_arg(owner)
    r = ranges.today(pid)
    if owner:
        own = trading.owners(pid)
        r["items"] = [i for i in r["items"] if own.get(i["symbol"]) == owner]
    return r


def history(symbol, days=120):
    """Stored daily closes and volume for one stock, plus indicators worked out from the full stored history.
    Only daily closes are stored: open, high and low of past days are not available."""
    symbol = safe_symbol(symbol)
    c = db.row("SELECT price_p, change_pct, quote_updated FROM companies WHERE symbol=?", (symbol,))
    if not c:
        raise ValueError(f"{symbol} is not in the discovered universe")
    try:
        days = max(20, min(int(days), HISTORY_MAX_DAYS))
    except (TypeError, ValueError):
        raise ValueError("days must be a number")
    bars, _ = xmlstore.load_history(symbol)
    closes = [b["c"] for b in bars]
    out = {"symbol": symbol, "bars_stored": len(bars), "last_price": pkr(c["price_p"]), "last_change_pct": c["change_pct"],
           "price_time": c["quote_updated"], "bars": [{"d": b["d"], "c": b["c"], "v": b["v"], "provisional": b["provisional"]} for b in bars[-days:]],
           "indicators": {}, "note": "Daily closes only. Open, high and low of past days are not stored. A provisional bar is today's unfinished day."}
    if len(closes) >= 20:
        last = closes[-1]
        r = lambda x: None if x is None else round(x, 4)
        ret = lambda n: round((last / closes[-1 - n] - 1) * 100, 2) if len(closes) > n else None
        vols = [b["v"] for b in bars[-20:] if b["v"]]
        moves = [abs(closes[i] / closes[i - 1] - 1) * 100 for i in range(max(1, len(closes) - 14), len(closes))]
        w = closes[-252:]
        out["indicators"] = {
            "sma20": r(ind.sma(closes, 20)), "sma50": r(ind.sma(closes, 50)), "sma200": r(ind.sma(closes, 200)),
            "ema12": r(ind.ema(closes, 12)), "ema26": r(ind.ema(closes, 26)), "rsi14": r(ind.rsi(closes)), "macd": r(ind.macd(closes)),
            "volatility_pct": r(ind.volatility_pct(closes)), "avg_daily_move_pct_14d": r(sum(moves) / len(moves)) if moves else None,
            "support_20d": min(closes[-20:]), "resistance_20d": max(closes[-20:]), "high_52w": max(w), "low_52w": min(w),
            "from_52w_high_pct": round((last / max(w) - 1) * 100, 2),
            "return_1d_pct": ret(1), "return_5d_pct": ret(5), "return_20d_pct": ret(20), "return_60d_pct": ret(60),
            "avg_volume_20d": int(sum(vols) / len(vols)) if vols else None,
            "volume_vs_avg": round(bars[-1]["v"] / (sum(vols) / len(vols)), 2) if vols and bars[-1]["v"] else None}
    return out


def trades(pid, limit):
    return [{"id": t["id"], "ts": t["ts"], "symbol": t["symbol"], "side": t["side"], "shares": t["shares"], "price": t["price"],
             "fee": t["fee"], "realized": t["realized"] if t["side"] == "SELL" else None, "source": t["source"], "reason": t["reason"]}
            for t in trading.trade_history(pid, all_epochs=True, limit=limit)]


def notifications(pid=None, after=0, limit=30, token_id=None):
    """Feed of things worth a phone alert: autopilot trades, alerts that need a decision, and system problems.
    `cursor` is the highest event id examined - send it back as `after` next time."""
    q, args = "SELECT * FROM events WHERE id>?", [after]
    if pid:
        q += " AND (profile_id=? OR profile_id=0)"
        args.append(pid)
    order = "ASC" if after else "DESC"
    rows = db.rows(q + f" AND kind IN ('autopilot','scan','alert','priceorder','pricealert','watchalert','notice') ORDER BY id {order} LIMIT 400", args)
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
        if e["kind"] == "pricealert":
            if token_id != "any" and det.get("token_id") not in (None, token_id):               # another phone's alert ("any" is the push sender)
                continue
            out.append({"id": e["id"], "ts": e["ts"], "profile_id": e["profile_id"] or None, "profile": names.get(e["profile_id"]), "type": "pricealert",
                        "level": "price", "title": e["message"], "body": [x for x in (det.get("note"),) if x], "trades": [],
                        "symbol": det.get("symbol"), "price": det.get("price"), "direction": det.get("direction"), "alert_id": det.get("alert_id"),
                        **({"token_id": det.get("token_id")} if token_id == "any" else {})})
            continue
        if e["kind"] == "watchalert":
            out.append({"id": e["id"], "ts": e["ts"], "profile_id": e["profile_id"] or None, "profile": names.get(e["profile_id"]), "type": "watchalert",
                        "level": "watch", "title": e["message"], "body": [], "trades": [], "symbol": det.get("symbol"), "verdict": det.get("verdict")})
            continue
        if e["kind"] == "alert":
            level, title, body = "warning", e["message"], warns or [c["t"] for c in det.get("children", [])][:3]
        elif tr:
            level = "warning" if needs_you else "trade"
            title = (f"{'Bought' if tr[0]['side'] == 'BUY' else 'Sold'} {tr[0]['shares']:,} {tr[0]['symbol']}" if len(tr) == 1
                     else f"{len(tr)} trades by the autopilot")
            if e["kind"] == "priceorder":
                title = e["message"]
            body = [f"{'Bought' if t['side'] == 'BUY' else 'Sold'} {t['shares']:,} {t['symbol']} @ PKR {t['price']:,.2f}"
                    + (f" ({t['realized']:+,.2f} realised)" if t["realized"] is not None else "") + (f" - {t['reason']}" if t["reason"] else "")
                    for t in tr]
        elif e["kind"] == "priceorder":
            level, title, body = "warning", e["message"], []               # an order that expired unfilled
        elif needs_you:
            level, title, body = "warning", e["message"], warns[:3]
        else:
            continue
        out.append({"id": e["id"], "ts": e["ts"], "profile_id": e["profile_id"] or None, "profile": names.get(e["profile_id"]), "type": e["kind"],
                    "level": level, "title": title, "body": body[:6], "trades": tr})
    return {"notifications": out[-limit:] if after else out[-limit:], "cursor": cursor}


# ---------------- price orders ----------------
def po_check(pid, symbol, side, shares, price):
    """Today's range for a stock, and (when price is given) when an order at that price would fire and any cautions."""
    if price in (None, ""):
        return priceorders.range_info(symbol)
    return priceorders.check(pid, symbol, side, shares, price)


def po_create(pid, token, body):
    cid = str(body.get("client_id") or "")
    if not CLIENT_ID_RE.fullmatch(cid):
        raise ValueError("client_id is required: 8-64 letters, digits, - or _. Make a new one for each price order and reuse it only to retry that same order")
    symbol = safe_symbol(body.get("symbol"))
    _check_agent_scope(token, pid, symbol, str(body.get("side") or "").upper())
    now = time.time()
    recent = [t for t in _order_times.get(token["id"], []) if now - t < 60]
    if len(recent) >= ORDERS_PER_MINUTE:
        raise ValueError(f"Too many orders: at most {ORDERS_PER_MINUTE} per minute per token")
    confirm = body.get("confirm") in (True, "true", "True", 1, "1")
    r = priceorders.create(pid, symbol, body.get("side"), body.get("shares"), body.get("price"), confirm=confirm, source=f"api: {token['name']}",
                           client_id=cid, reason=body.get("reason"))
    if not r["replayed"]:
        _order_times[token["id"]] = recent + [now]
    return r


# ---------------- the endpoint catalog (one source for the Mobile API page, OpenAPI and the tests) ----------------
BASE_PATH = "/api/m/v1"
_P = {"name": "id", "in": "path", "required": True, "desc": "Profile id from /profiles", "example": 1}
CATALOG = [
    dict(id="health", group="Connect", method="GET", path="/health", scope="none", title="Is the server reachable? (no token)",
         desc="Needs no token and returns no data. Call it before anything else to tell a wrong address or a stopped server from a wrong token: "
              "if this answers ok but /ping says 401, the address is right and the token is missing or wrong.", params=[],
         response={"ok": True, "api": 1, "time": "2026-12-01T11:30:00+05:00"}),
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
                   "auto_buy": {"on": False, "auto_sell": True, "budget": 0.0, "max_positions": 5, "risk": "balanced", "min_turnover": 10000000,
                                "max_high_risk_pct": 20.0, "max_sector_pct": 25.0, "horizons": ["short", "medium", "long"], "max_per_sector": 2, "max_buys_per_day": 3, "stop_after_loss_pct": 0.0, "max_rsi": 70.0, "max_gain_20d": 30.0,
                                "max_gain_today": 5.0, "min_position": 20000}, "whatsapp_on": False}),
    dict(id="dashboard", group="Dashboard", method="GET", path="/profiles/{id}/dashboard", scope="read", title="Dashboard",
         desc="The four dashboard cards (invested, cash, profit, loss), the autopilot status line and the market indices.", params=[_P],
         response={"profile": {"id": 1, "name": "Long-term PKR 1M"}, "scorecard": {"total_invested": 650733.63, "available_cash": 499198.81, "equity": 1144532.68},
                   "status": {"headline": "Market open", "market_open": True}, "indices": [{"label": "KSE-100", "last": 177417.71, "change_pct": 0.38, "stale": False, "asof": None}],
                   "generated": "2026-12-01T11:30:00+05:00"}),
    dict(id="holdings", group="Dashboard", method="GET", path="/profiles/{id}/holdings", scope="read", title="Holdings",
         desc="Open positions with price, profit/loss, verdict and weight in the portfolio. owner says who manages each one: manual (you), auto (Auto-buy) or asad (the Asad agent). "
              "Add ?owner=manual to get only the stocks managed by hand. stop and target are the stop-loss and target saved with the position from the trade ticket (null when none); "
              "levels_state is active, stop_hit or target_hit. horizon is short, medium, long or null; stop is the stop that applies now (for a trailing plan the highest price since the buy minus trail_pct), and exit_label is the status shown in My Money (Hold - Trend Intact, Hold - Trend Weak, Near Target, Target Reached, Stop Triggered). With Auto-sell on, the autopilot sells a position whose plan is reached; otherwise they only alert you.",
         params=[_P, {"name": "owner", "in": "query", "required": False, "desc": "manual, auto or asad. Without it every holding is returned", "example": "manual"}],
         response={"holdings": [{"symbol": "EFERT", "name": "Engro Fertilizers", "shares": 1000, "avg_cost": 220.07, "cost": 220070.0, "price": 224.5, "value": 224500.0,
                                 "pl": 4430.0, "pl_pct": 2.01, "change_pct": 0.8, "shariah": "Islamic", "verdict": "BUY", "signal_source": "investing",
                                 "signal_ts": "2026-12-01T11:20:00+05:00", "rsi": 58.2, "macd": 1.1, "ma_buy": 9, "ma_sell": 3, "weight_pct": 19.6, "manual_lock": 1, "owner": "manual",
                                 "stop": 205.0, "target": 262.0, "stop_pct": -8.69, "target_pct": 16.7, "loss_at_stop": 19500.0, "gain_at_target": 37500.0, "levels_state": "active",
                                 "stop_saved": 205.0, "stage2": False, "horizon": "medium", "horizon_label": "Medium-Term", "trail_pct": 5.0, "peak": 228.0, "exit_status": "hold",
                                 "exit_label": "Hold - Trend Intact", "horizon_suggested": None, "horizon_suggested_label": None}]}),
    dict(id="trades", group="Dashboard", method="GET", path="/profiles/{id}/trades", scope="read", title="Trade history",
         desc="Newest first. source is MANUAL, AUTOPILOT, GUARDRAIL or ASAD (the Asad agent).",
         params=[_P, {"name": "limit", "in": "query", "required": False, "desc": "1-200, default 50", "example": 50}],
         response={"trades": [{"id": 12, "ts": "2026-12-01T10:15:00+05:00", "symbol": "EFERT", "side": "BUY", "shares": 1000, "price": 220.07, "fee": 330.1,
                               "realized": None, "source": "MANUAL", "reason": "Mobile app: My phone"}]}),
    dict(id="realized", group="Dashboard", method="GET", path="/profiles/{id}/realized", scope="read", title="Realized profit for a day",
         desc="Profit actually locked in by sales on one day (default today, Pakistan time), after every charge. net_realized = received after the sell charges minus what the "
              "shares cost, buy charges included. before_charges shows what the trades made and charges_on_sold what the charges took. Charges follow the PSX Schedule of Charges "
              "plus the broker commission and sales tax from Settings; capital gains tax is not included. estimated is true for shares bought before charges were itemised.",
         params=[_P, {"name": "date", "in": "query", "required": False, "desc": "YYYY-MM-DD, default today", "example": "2026-12-02"}],
         response={"date": "2026-12-02", "profile_id": 1, "sells": 1, "buys": 1, "net_realized": 4210.55, "before_charges": 4876.4, "charges_on_sold": 665.85, "wins": 1, "losses": 0,
                   "charges_paid_today": 1288.1, "charge_items": [{"label": "Broker commission", "amount": 660.0}],
                   "trades": [{"time": "14:12", "symbol": "EFERT", "shares": 1000, "source": "MANUAL", "buy_avg": 220.0, "sell_price": 224.9, "before_charges": 4900.0,
                               "buy_charges": 330.9, "sell_charges": 337.5, "charges": 668.4, "net": 4231.6, "net_pct": 1.9, "estimated": False,
                               "sell_charge_items": [{"label": "Broker commission", "amount": 337.35}], "reason": "Mobile app: My phone"}],
                   "schedule": {"as_of": "December 18, 2024", "url": "https://www.psx.com.pk/psx/themes/psx/uploads/Schedule-of-Charges-Updated-as-on-December-18-2024.pdf"},
                   "note": "Net = what you received after the sell charges minus what the shares cost, buy charges included."}),
    dict(id="performance", group="Dashboard", method="GET", path="/profiles/{id}/performance", scope="read", title="Performance by day, week or month",
         desc="One point per period (the last 30 days, 26 weeks or 24 months): how much was invested in stocks, what those stocks were worth, cash, the total value of the money, "
              "profit and loss taken by selling, and the unrealized profit and loss of what was still held. Balances are the period's last close; realized profit and loss are added up over the period.",
         params=[_P, {"name": "period", "in": "query", "required": False, "desc": "day, week or month (default day)", "example": "week"}],
         response={"profile_id": 1, "profile": "Main", "period": "week", "since": "2026-11-02", "as_of": "2026-12-02",
                   "periods": [{"key": "2026-11-30", "label": "Wk 30 Nov", "start": "2026-11-30", "end": "2026-12-02", "invested": 220000.0, "market_value": 231500.0, "cash": 280000.0,
                                "equity": 511500.0, "capital": 500000.0, "growth": 11500.0, "growth_pct": 2.3, "change": 4200.0, "unrealized_profit": 12000.0, "unrealized_loss": 500.0,
                                "unrealized_net": 11500.0, "realized_profit": 3100.0, "realized_loss": 0.0, "realized_net": 3100.0, "bought": 0.0, "sold": 45000.0, "fees": 160.0,
                                "positions": [{"symbol": "EFERT", "shares": 1000, "invested": 220000.0, "value": 231500.0, "pl": 11500.0, "pl_pct": 5.23}],
                                "sold_stocks": [{"symbol": "HUBC", "realized": 3100.0}]}],
                   "now": {"equity": 511500.0, "cash": 280000.0, "invested": 220000.0, "market_value": 231500.0, "growth": 11500.0, "growth_pct": 2.3},
                   "note": "Rebuilt from your trades and cash ledger using daily closing prices."}),
    dict(id="ledger", group="Dashboard", method="GET", path="/profiles/{id}/ledger", scope="read", title="Money ledger",
         desc="Every cash movement with a running balance. Page backwards with before=next_before.",
         params=[_P, {"name": "filter", "in": "query", "required": False, "desc": "all | trades | fees | cash", "example": "all"},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-500, default 100", "example": 100},
                 {"name": "before", "in": "query", "required": False, "desc": "Ledger line id to continue from", "example": 120}],
         response=None),
    dict(id="stocks", group="Buy and sell", method="GET", path="/stocks", scope="read", title="Find a stock",
         desc="Search by symbol or company name for the order screen. Without q it lists symbols alphabetically. Use limit (up to 100) with offset to page through every stock (total says how many there are).",
         params=[{"name": "q", "in": "query", "required": False, "desc": "Part of the symbol or name", "example": "efert"},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-100, default 20", "example": 20},
                 {"name": "offset", "in": "query", "required": False, "desc": "How many to skip (for the next page), default 0", "example": 0}],
         response={"stocks": [{"symbol": "EFERT", "name": "Engro Fertilizers", "sector": "Fertilizer", "price": 224.5, "change_pct": 0.8, "volume": 1250000,
                               "risk_tier": "MEDIUM", "shariah": "Islamic"}], "total": 1, "offset": 0}),
    dict(id="stock", group="Buy and sell", method="GET", path="/stocks/{symbol}", scope="read", title="One stock",
         desc="Price, risk tier and the latest technical verdict for one symbol.",
         params=[{"name": "symbol", "in": "path", "required": True, "desc": "PSX symbol", "example": "EFERT"}],
         response={"symbol": "EFERT", "name": "Engro Fertilizers", "sector": "Fertilizer", "price": 224.5, "change_pct": 0.8, "volume": 1250000, "risk_tier": "MEDIUM",
                   "shariah": "Islamic", "volatility_pct": 1.4, "price_time": "2026-12-01T11:25:00+05:00", "verdict": "BUY", "verdict_source": "investing",
                   "rsi": 58.2, "macd": 1.1, "ma_buy": 9, "ma_sell": 3}),
    dict(id="day_range", group="Dashboard", method="GET", path="/profiles/{id}/day-range", scope="read", title="Today's range of the holdings",
         desc="For each holding: PSX's circuit limits for today (fixed at the open), the day's low and high so far, where the price sits, and whether the profile's profit target "
              "and loss limit can trigger today. Add ?owner=manual for the hand-managed stocks only. Reads PSX pages, so the first call can take a few seconds.",
         params=[_P, {"name": "owner", "in": "query", "required": False, "desc": "manual, auto or asad", "example": "manual"}],
         response={"items": [{"symbol": "EFERT", "price": 224.5, "avg_cost": 220.07, "circuit": {"low": 202.05, "high": 246.95}, "day": {"low": 223.1, "high": 225.9},
                              "source": "PSX company page", "asof": "2026-12-01T11:25:00+05:00", "state": "mid", "state_text": "Trading in the middle of today's range.",
                              "notes": ["Your profit target (PKR 264.08) is above today's upper limit (PKR 246.95), so it cannot trigger today."],
                              "target_price": 264.08, "stop_price": 198.06, "to_upper_pct": 10.0, "to_lower_pct": 10.0, "day_pos_pct": 50.0}],
                   "max_profit_pct": 20.0, "max_loss_pct": 10.0, "about": "The limit is the price band PSX fixes at the open ..."}),
    dict(id="stock_history", group="Buy and sell", method="GET", path="/stocks/{symbol}/history", scope="read", title="Price history and indicators",
         desc="Stored daily closes and volume (newest last) plus indicators worked out from the whole stored history: moving averages, RSI, MACD, volatility, 20-day support and "
              "resistance, 52-week range, 1/5/20/60-day returns and volume against its 20-day average. Daily closes only: open, high and low of past days are not stored.",
         params=[{"name": "symbol", "in": "path", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                 {"name": "days", "in": "query", "required": False, "desc": "How many recent bars to return, 20-1000, default 120", "example": 120}],
         response={"symbol": "EFERT", "bars_stored": 640, "last_price": 224.5, "last_change_pct": 0.8, "price_time": "2026-12-01T11:25:00+05:00",
                   "bars": [{"d": "2026-12-01", "c": 224.5, "v": 1250000, "provisional": True}],
                   "indicators": {"sma20": 221.3, "sma50": 218.9, "sma200": 205.4, "ema12": 222.1, "ema26": 220.0, "rsi14": 58.2, "macd": 1.1, "volatility_pct": 1.4,
                                  "avg_daily_move_pct_14d": 1.1, "support_20d": 214.0, "resistance_20d": 226.8, "high_52w": 231.0, "low_52w": 170.2, "from_52w_high_pct": -2.8,
                                  "return_1d_pct": 0.8, "return_5d_pct": 2.1, "return_20d_pct": 5.4, "return_60d_pct": 9.9, "avg_volume_20d": 980000, "volume_vs_avg": 1.28},
                   "note": "Daily closes only. Open, high and low of past days are not stored. A provisional bar is today's unfinished day."}),
    dict(id="stock_detail", group="Buy and sell", method="GET", path="/stocks/{symbol}/detail", scope="read", title="Full stock page",
         desc="Price, performance, technical and fundamental sections: the same data as the dashboard's Stock Detail page.",
         params=[{"name": "symbol", "in": "path", "required": True, "desc": "PSX symbol", "example": "EFERT"}], response=None),
    dict(id="preview", group="Buy and sell", method="GET", path="/profiles/{id}/orders/preview", scope="read", title="Preview an order",
         desc="Shows price, charges (itemised), total and the cash left, and whether the order would be accepted right now. Nothing is traded.",
         params=[_P, {"name": "symbol", "in": "query", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                 {"name": "side", "in": "query", "required": True, "desc": "BUY or SELL", "example": "BUY"},
                 {"name": "shares", "in": "query", "required": True, "desc": "Whole number of shares", "example": 100}],
         response={"profile_id": 1, "symbol": "EFERT", "name": "Engro Fertilizers", "side": "BUY", "shares": 100, "price": 224.5, "gross": 22450.0, "fee": 39.79,
                   "charges": [{"label": "Broker commission", "amount": 33.68}, {"label": "PSX trading fee", "amount": 0.79}, {"label": "SECP levy", "amount": 0.15},
                               {"label": "Sales tax on PSX fees", "amount": 0.12}, {"label": "Sales tax on commission", "amount": 5.05}],
                   "total": 22489.79, "cash_before": 499198.81, "cash_after": 476715.13, "held_shares": 1000, "max_shares": 2200, "ok": True, "problems": [],
                   "price_time": "2026-12-01T11:25:00+05:00"}),
    dict(id="order", group="Buy and sell", method="POST", path="/profiles/{id}/orders", scope="trade", title="Place a BUY or SELL order",
         desc="Places one simulated order at the current price. Needs a trade token. client_id must be new for each order; send the same one only to retry "
              "that order after a dropped connection (the answer is replayed and nothing is traded twice). Orders are marked MANUAL, so autopilot leaves them "
              "alone unless the profile manages manual holdings. A trade_manual token (for an outside agent) is accepted only for stocks the profile holds and manages by hand, and a trade_agent token also for opening a position in a stock nobody holds; "
              "any other symbol is refused with a 400. reason is optional free text (up to 200 characters) shown in the trade history.",
         params=[_P], body=[{"name": "side", "required": True, "desc": "BUY or SELL", "example": "BUY"},
                            {"name": "symbol", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                            {"name": "shares", "required": True, "desc": "Whole number of shares", "example": 100},
                            {"name": "client_id", "required": True, "desc": "8-64 letters, digits, - or _ (for example a UUID)", "example": "7c1f2a9e-3b4d-4e5f-8a6b-9c0d1e2f3a4b"},
                            {"name": "reason", "required": False, "desc": "Why (optional, up to 200 characters)", "example": "Agent: trend broke below the 50-day average"}],
         response={"order": {"id": 13, "symbol": "EFERT", "side": "BUY", "shares": 100, "price": 224.5, "fee": 39.79, "realized": 0.0, "source": "MANUAL", "archetype": "", "regime": "",
                             "charges": [{"label": "Broker commission", "amount": 33.68}, {"label": "PSX trading fee", "amount": 0.79}, {"label": "Sales tax on commission", "amount": 5.05}, {"label": "SECP levy", "amount": 0.15}, {"label": "Sales tax on PSX fees", "amount": 0.12}]},
                   "cash": 476715.13, "holding": {"symbol": "EFERT", "shares": 1100}, "replayed": False}),
    dict(id="price_orders", group="Price orders", method="GET", path="/profiles/{id}/price-orders", scope="read", title="Waiting price orders",
         desc="Orders that wait for a price: buy or sell a stock when it reaches a level you chose inside today's range. They are day orders and are placed as normal MANUAL orders "
              "when the price is reached. Default: the ones still waiting. status=all adds the last 60 finished ones (filled, expired, cancelled, failed).",
         params=[_P, {"name": "status", "in": "query", "required": False, "desc": "waiting (default) or all", "example": "waiting"}],
         response={"orders": [{"id": 3, "symbol": "EFERT", "name": "Engro Fertilizers", "side": "SELL", "shares": 500, "price": 232.0, "direction": "up", "kind": "take profit",
                               "fires_when": "Sell when the price rises to PKR 232.00 or higher", "status": "pending", "price_now": 224.5, "away_pct": 3.34,
                               "created": "2026-12-02T09:50:00+05:00", "expires": "2026-12-02", "note": None, "trade_id": None, "filled_at": None,
                               "source": "dashboard", "reason": ""}]}),
    dict(id="price_order_check", group="Price orders", method="GET", path="/profiles/{id}/price-orders/check", scope="read", title="Check a price against today's range",
         desc="Nothing is saved. With only symbol it returns today's price limits and the day's range so far. With side, shares and price it also says when such an order would fire, what it "
              "would cost, and any cautions. A caution with confirm=true (the price is outside today's limits, so it can never be reached today) must be confirmed when you create the order.",
         params=[_P, {"name": "symbol", "in": "query", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                 {"name": "side", "in": "query", "required": False, "desc": "BUY or SELL", "example": "SELL"},
                 {"name": "shares", "in": "query", "required": False, "desc": "Whole number of shares", "example": 500},
                 {"name": "price", "in": "query", "required": False, "desc": "The level in PKR", "example": 232.0}],
         response={"symbol": "EFERT", "name": "Engro Fertilizers", "side": "SELL", "shares": 500, "price": 232.0, "price_now": 224.5, "direction": "up", "kind": "take profit",
                   "fires_when": "Sell when the price rises to PKR 232.00 or higher", "away_pct": 3.34,
                   "range": {"circuit": {"low": 207.7, "high": 241.3}, "day": {"low": 223.1, "high": 225.9}, "estimated": False, "source": "PSX company page", "market_open": True},
                   "expires": "2026-12-02", "estimate": {"gross": 116000.0, "fee": 174.0, "total": 115826.0},
                   "cautions": [], "notes": ["Prices are checked every few minutes while the market is open."], "needs_confirm": False}),
    dict(id="price_order_create", group="Price orders", method="POST", path="/profiles/{id}/price-orders", scope="trade", title="Set a price order",
         desc="Buy or sell when the price reaches a level. If the level is above the current price it fires when the price rises to it, if below when it falls to it. "
              "If the level is outside today's price limits it is refused with a caution unless confirm is true (it can then never fire today and is cancelled at the end of the day). "
              "client_id must be new for each order; resend the same one only to retry. A trade_manual token works only for stocks the profile holds and manages by hand (trade_agent: also a stock nobody holds, when buying). Day order: "
              "it expires at the close of the trading day it was made for.",
         params=[_P], body=[{"name": "side", "required": True, "desc": "BUY or SELL", "example": "SELL"},
                            {"name": "symbol", "required": True, "desc": "PSX symbol", "example": "EFERT"},
                            {"name": "shares", "required": True, "desc": "Whole number of shares", "example": 500, "type": "integer"},
                            {"name": "price", "required": True, "desc": "The level in PKR", "example": 232.0, "type": "number"},
                            {"name": "client_id", "required": True, "desc": "8-64 letters, digits, - or _ (for example a UUID)", "example": "9d2b6f40-1c3e-4a7b-8e5d-0f1a2b3c4d5e"},
                            {"name": "confirm", "required": False, "desc": "true to set it although the level is outside today's limits", "example": False, "type": "boolean"},
                            {"name": "reason", "required": False, "desc": "Why (optional, up to 200 characters)", "example": "Take profit near resistance"}],
         response={"order": {"id": 3, "symbol": "EFERT", "name": "Engro Fertilizers", "side": "SELL", "shares": 500, "price": 232.0, "direction": "up", "kind": "take profit",
                             "fires_when": "Sell when the price rises to PKR 232.00 or higher", "status": "pending", "price_now": 224.5, "away_pct": 3.34,
                             "created": "2026-12-02T09:50:00+05:00", "expires": "2026-12-02", "note": None, "trade_id": None, "filled_at": None, "source": "api: My agent", "reason": ""},
                   "check": {"cautions": [], "needs_confirm": False}, "replayed": False}),
    dict(id="price_order_cancel", group="Price orders", method="DELETE", path="/profiles/{id}/price-orders/{order_id}", scope="trade", title="Cancel a waiting price order",
         desc="Cancels one waiting order. Needs a trade token (any type). An order already being filled or finished cannot be cancelled.",
         params=[_P, {"name": "order_id", "in": "path", "required": True, "desc": "Price order id from the list", "example": 3}],
         response={"order": {"id": 3, "symbol": "EFERT", "status": "cancelled"}}),
    dict(id="price_alert_list", group="Price alerts", method="GET", path="/price-alerts", scope="read", title="My price alerts",
         desc="The alerts this phone has set, newest first, with the current price of each stock. status is active (default), triggered, cancelled or all. Alerts belong to the token, so a phone sees only its own.",
         params=[{"name": "status", "in": "query", "required": False, "desc": "active, triggered, cancelled or all (default active)", "example": "active"},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-500, default 100", "example": 100}],
         response={"alerts": [{"id": 7, "symbol": "EFERT", "kind": "above", "price": 185.0, "pct": None, "reference_price": None, "repeat": False, "status": "active",
                               "waiting_to_rearm": False, "profile_id": None, "note": "", "created": "2026-12-02T10:00:00+05:00", "fires": 0, "last_fired": None,
                               "last_price": None, "current_price": 181.2, "rule": "Tell me when EFERT rises to PKR 185.00 or more"}]}),
    dict(id="price_alert_create", group="Price alerts", method="POST", path="/price-alerts", scope="read", title="Set a price alert",
         desc="Tell me when a stock rises or falls. kind above: the price rises to price or more. below: it falls to price or less. rise_pct and fall_pct: it moves by pct percent from the price now. "
              "It fires once, then the alert is finished, unless repeat is true (a level alert then fires again only after the price has gone back across the level). The alert shows up in /notifications "
              "(type pricealert) on your next poll, usually within a few minutes of the price change. Any token may set alerts, including a view-only one. At most 50 active alerts per phone. "
              "Send a new client_id for each alert and reuse it only to retry the same one: the answer then has duplicate true and no second alert is made.",
         params=[],
         body=[{"name": "client_id", "required": True, "desc": "8-64 letters, digits, - or _. New for every alert", "example": "pa-2026-12-02-0001"},
               {"name": "symbol", "required": True, "desc": "Stock symbol", "example": "EFERT"},
               {"name": "kind", "required": True, "desc": "above, below, rise_pct or fall_pct", "example": "above"},
               {"name": "price", "required": False, "desc": "Rupees. Required for above and below", "example": 185.0, "type": "number"},
               {"name": "pct", "required": False, "desc": "Percent, 0.1 to 100. Required for rise_pct and fall_pct", "example": 5, "type": "number"},
               {"name": "repeat", "required": False, "desc": "true to keep alerting (default false)", "example": False, "type": "boolean"},
               {"name": "profile_id", "required": False, "desc": "Tag the alert with a profile (optional)", "example": 1, "type": "integer"},
               {"name": "note", "required": False, "desc": "Short text shown in the notification, up to 120 characters", "example": "Take profit"}],
         response={"alert": {"id": 7, "symbol": "EFERT", "kind": "above", "price": 185.0, "pct": None, "reference_price": None, "repeat": False, "status": "active",
                             "waiting_to_rearm": False, "profile_id": None, "note": "", "created": "2026-12-02T10:00:00+05:00", "fires": 0, "last_fired": None,
                             "last_price": None, "current_price": 181.2, "rule": "Tell me when EFERT rises to PKR 185.00 or more"}, "duplicate": False}),
    dict(id="price_alert_cancel", group="Price alerts", method="DELETE", path="/price-alerts/{alert_id}", scope="read", title="Cancel a price alert",
         desc="Stops one of this phone's alerts. Cancelling a finished alert changes nothing.",
         params=[{"name": "alert_id", "in": "path", "required": True, "desc": "Alert id from the list", "example": 7}],
         response={"alert": {"id": 7, "symbol": "EFERT", "kind": "above", "status": "cancelled"}}),
    dict(id="upload_create", group="Uploads", method="POST", path="/uploads", scope="read", title="Upload a picture, video or audio file",
         desc="Saves the file on the server in Uploads/<mobile_id>/. Send multipart/form-data with the file in the field file. mobile_id is a name the app picks for the phone "
              "(3-64 letters, digits, dot, dash, underscore); the first upload ties it to this token, and later uploads with a different ID are refused. If you send none, token-<token id> is used. "
              "Accepted: jpg, png, gif, webp, heic, mp4, mov, 3gp, webm, mp3, m4a, aac, wav, ogg, flac. Up to 25 MB a file, 500 MB and 5,000 files per phone. "
              "Sending the same bytes again returns duplicate true and keeps one copy. Any token may upload.",
         params=[], content_type="multipart/form-data",
         body=[{"name": "file", "required": True, "desc": "The media file (a file part, not text)", "example": "IMG_0042.jpg", "type": "file"},
               {"name": "mobile_id", "required": False, "desc": "Name for this phone. Can also be sent as the X-Mobile-Id header", "example": "pixel-8-asad"},
               {"name": "note", "required": False, "desc": "Short text kept with the file, up to 200 characters", "example": "Chart screenshot"}],
         response={"file": {"name": "20261202-104530_a1b2c3_IMG_0042.jpg", "original_name": "IMG_0042.jpg", "size": 482113, "type": "image/jpeg", "uploaded": "2026-12-02T10:45:30+05:00",
                            "note": "Chart screenshot", "sha256": "9f2c0a...", "path": "Uploads/pixel-8-asad/20261202-104530_a1b2c3_IMG_0042.jpg",
                            "url": "/uploads/20261202-104530_a1b2c3_IMG_0042.jpg"}, "duplicate": False, "mobile_id": "pixel-8-asad"}),
    dict(id="upload_list", group="Uploads", method="GET", path="/uploads", scope="read", title="My uploaded files",
         desc="The files this phone has uploaded, newest first, with its mobile ID, folder, space used and limits.",
         params=[{"name": "limit", "in": "query", "required": False, "desc": "1-200, default 50", "example": 50},
                 {"name": "offset", "in": "query", "required": False, "desc": "Skip this many", "example": 0}],
         response={"mobile_id": "pixel-8-asad", "count": 1, "total_bytes": 482113, "quota_bytes": 524288000, "max_file_bytes": 26214400, "folder": "Uploads/pixel-8-asad",
                   "files": [{"name": "20261202-104530_a1b2c3_IMG_0042.jpg", "original_name": "IMG_0042.jpg", "size": 482113, "type": "image/jpeg", "uploaded": "2026-12-02T10:45:30+05:00",
                              "note": "Chart screenshot", "sha256": "9f2c0a...", "path": "Uploads/pixel-8-asad/20261202-104530_a1b2c3_IMG_0042.jpg",
                              "url": "/uploads/20261202-104530_a1b2c3_IMG_0042.jpg"}]}),
    dict(id="upload_get", group="Uploads", method="GET", path="/uploads/{name}", scope="read", title="Download one of my files",
         desc="Returns the file itself (not JSON). Only this phone's own files can be fetched. Use the name from the list.",
         params=[{"name": "name", "in": "path", "required": True, "desc": "File name from the list", "example": "20261202-104530_a1b2c3_IMG_0042.jpg"}], response=None),
    dict(id="upload_delete", group="Uploads", method="DELETE", path="/uploads/{name}", scope="read", title="Delete one of my files",
         desc="Removes the file from the server. Only this phone's own files.",
         params=[{"name": "name", "in": "path", "required": True, "desc": "File name from the list", "example": "20261202-104530_a1b2c3_IMG_0042.jpg"}],
         response={"deleted": "20261202-104530_a1b2c3_IMG_0042.jpg", "mobile_id": "pixel-8-asad"}),
    dict(id="push_register", group="Notifications", method="POST", path="/push/register", scope="read", title="Register this phone for push notifications",
         desc="Tells the server to push alerts to this phone through Firebase Cloud Messaging. Send the phone's FCM token and the profile(s) the user is logged in with: the phone then gets a push for each buy, "
              "sell, autopilot or guardrail action and price alert of those profiles (and system warnings), and nothing about other profiles. Call it again whenever the FCM token changes or the user logs in "
              "with another profile; it replaces the earlier registration of the same token. Leave profile_ids out (or empty) to get every profile. Any token may register. "
              "push_ready in the answer is false until the server has its Firebase key; registering still works and pushes start once it has. "
              "Each push carries a notification (title, body) and data: id (the /notifications id), type, level, profile_id and symbol, so the app can open the right screen.",
         params=[],
         body=[{"name": "fcm_token", "required": True, "desc": "Firebase registration token of this phone", "example": "fGx3...:APA91b..."},
               {"name": "profile_ids", "required": False, "desc": "Profiles this phone is logged in with. Missing or empty means all profiles", "example": [1], "type": "array"},
               {"name": "platform", "required": False, "desc": "android (default), ios or web", "example": "android"},
               {"name": "name", "required": False, "desc": "A name for this phone, shown on the dashboard", "example": "Asad's Pixel"}],
         response={"registered": True, "profile_ids": [1], "platform": "android", "push_ready": True, "note": ""}),
    dict(id="push_unregister", group="Notifications", method="DELETE", path="/push/register", scope="read", title="Stop push notifications for this phone",
         desc="Forgets the phone (for example when the user logs out). Send the same fcm_token in the JSON body. Only the token that registered it can remove it.",
         params=[], body=[{"name": "fcm_token", "required": True, "desc": "Firebase registration token to forget", "example": "fGx3...:APA91b..."}],
         response={"unregistered": True}),
    dict(id="notifications", group="Notifications", method="GET", path="/notifications", scope="read", title="Notifications",
         desc="Only things worth a phone alert: autopilot and guardrail trades, every buy or sell made by hand (type notice), items needing your decision, system problems, and this phone's price alerts. First call returns the latest and a "
              "cursor; send the cursor back as after to get only newer ones. Poll every 1-5 minutes. type says what it is (autopilot, scan, alert, priceorder, pricealert or notice). "
              "A pricealert item also has symbol, price, direction (up or down) and alert_id; it is shown only to the phone that set the alert.",
         params=[{"name": "after", "in": "query", "required": False, "desc": "Cursor from the previous answer (0 or missing = latest)", "example": 123},
                 {"name": "profile_id", "in": "query", "required": False, "desc": "Only this profile (system alerts always included)", "example": 1},
                 {"name": "limit", "in": "query", "required": False, "desc": "1-100, default 30", "example": 30}],
         response={"notifications": [{"id": 124, "ts": "2026-12-01T10:15:00+05:00", "profile_id": 1, "profile": "Long-term PKR 1M", "type": "autopilot", "level": "trade",
                                      "title": "Sold 500 OGDC", "body": ["Sold 500 OGDC @ PKR 308.69 (+4,210.00 realised) - reached max profit"],
                                      "trades": [{"side": "SELL", "symbol": "OGDC", "shares": 500, "price": 308.69, "amount": 154345.0, "source": "AUTOPILOT",
                                                  "reason": "reached max profit", "realized": 4210.0}]}], "cursor": 124}),
    dict(id="ai_snapshot", group="AI Manager", method="GET", path="/profiles/{id}/ai/snapshot", scope="read", title="AI decision snapshot",
         desc="Complete market, NCCPL institutional flow, self-learning archetype, open holdings and top liquid candidate bundle for Gemini AI or an external AI agent.",
         params=[{"name": "id", "in": "path", "required": True, "desc": "Profile id", "example": 1}],
         response={"generated_at": "2026-12-09T09:30:00+05:00", "profile": {"id": 1, "name": "Asad"}, "market_regime": {"tag": "KSE100_BULL"},
                   "nccpl_5d_sectors": [], "self_learning": {"kpis": {}, "archetypes": []}, "gemini_holdings": [], "other_holdings": [],
                   "candidates": [], "gemini_memory": {"kpis": {}, "playbook_rules": [], "ai_lessons": [], "recent_outcomes": []},
                   "rules": {"round_trip_fee_pct": 0.43, "min_expected_edge_pct": 2.0}}),
    dict(id="ai_decisions", group="AI Manager", method="POST", path="/profiles/{id}/ai/decisions", scope="trade", title="Upload AI trading decisions",
         desc="Validate and execute structured BUY / SELL / HOLD / SET_PLAN decisions under all server risk guardrails (budget, turnover, sector cap, Shariah, Fee-Edge Gate, and automatic Horizon plans).",
         params=[{"name": "id", "in": "path", "required": True, "desc": "Profile id", "example": 1}],
         body=[{"name": "market_stance", "required": False, "desc": "bullish, neutral, or defensive", "example": "bullish"},
               {"name": "summary", "required": False, "desc": "Short market & portfolio thesis", "example": "KSE-100 uptrend; deploying into liquid KSE-30 leaders"},
               {"name": "decisions", "required": True, "type": "array", "desc": "List of {action, symbol, allocation_pct, horizon, confidence, reason}", "example": [{"action": "BUY", "symbol": "FFC", "allocation_pct": 15, "horizon": "medium", "confidence": 82, "reason": "Strong institutional inflow"}]}],
         response={"ts": "2026-12-09T09:31:00+05:00", "actor": "GEMINI", "model": "gemini-2.5-flash", "market_stance": "bullish",
                   "summary": "KSE-100 uptrend", "bought": [], "sold": [], "held": [], "skipped": [], "notes": [], "trade_ids": []}),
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
        if e["scope"] == "none":
            op["security"] = []
            for code in ("401", "429"):
                op["responses"].pop(code, None)
        if e["scope"] == "trade":
            op["description"] += " Requires a token of type trade."
            op["responses"]["403"] = {"description": "The token is view-only"}
        if e["method"] == "POST":
            ctype = e.get("content_type") or "application/json"
            props = {}
            for b in e["body"]:
                t = b.get("type") or ("integer" if b["name"] == "shares" else "string")
                props[b["name"]] = {"type": "string", "format": "binary", "description": b["desc"]} if t == "file" else {"type": t, "description": b["desc"], "example": b["example"]}
            op["requestBody"] = {"required": True, "content": {ctype: {"schema": {"type": "object", "required": [b["name"] for b in e["body"] if b["required"]], "properties": props}}}}
        paths.setdefault(re.sub(r"\{id\}", "{id}", e["path"]), {})[e["method"].lower()] = op
    return {"openapi": "3.0.3", "info": {"title": "PSX Smart Advisor mobile API", "version": str(API_VERSION),
                                         "description": "Simulated money only. Not investment advice. Send Authorization: Bearer psx_..."},
            "servers": [{"url": server_url.rstrip("/") + BASE_PATH}],
            "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}}, "paths": paths}


def upload_post(token):
    f = request.files.get("file")
    if f is None:
        raise uploads.UploadError("Send the file as multipart/form-data in a field named file")
    if request.content_length and request.content_length > uploads.MAX_FILE_BYTES + 1024 * 1024:
        raise uploads.UploadError(f"The file is bigger than {uploads.MAX_FILE_BYTES // (1024 * 1024)} MB", 413)
    mid = request.form.get("mobile_id") or request.headers.get("X-Mobile-Id") or None
    return uploads.save(token, f.stream, f.filename, mid, request.form.get("note") or "")


def upload_list(token, limit, offset):
    dev = uploads.device_for(token, request.args.get("mobile_id") or None, create=False)
    if not dev:
        return {"mobile_id": None, "count": 0, "total_bytes": 0, "quota_bytes": uploads.DEVICE_QUOTA_BYTES, "max_file_bytes": uploads.MAX_FILE_BYTES, "files": [], "folder": None}
    return uploads.list_files(dev["mobile_id"], limit, offset)


def _own_device(token):
    dev = uploads.device_for(token, None, create=False)
    if not dev:
        raise uploads.UploadError("File not found", 404)
    return dev["mobile_id"]


def upload_get(token, name):
    p, f = uploads.file_path(_own_device(token), name)
    r = send_file(p, mimetype=f["mime"], conditional=True, download_name=f["original"] or f["name"])
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


def upload_delete(token, name):
    return uploads.delete(_own_device(token), name)


EXPORT_FORMATS = {"csv": "text/csv", "md": "text/markdown", "json": "application/json", "txt": "text/plain"}


def endpoint_rows(base_url="http://localhost:8501"):
    """Every endpoint as a flat row, for copying into a spreadsheet, a document or a client project."""
    root = base_url.rstrip("/") + BASE_PATH
    rows = []
    for e in CATALOG:
        q = [("{}{}".format(p["name"], "" if p["required"] else "?")) for p in e["params"] if p["in"] == "query"]
        rows.append({
            "group": e["group"], "id": e["id"], "method": e["method"], "path": e["path"], "url": root + e["path"],
            "title": e["title"], "token": "trade" if e["scope"] == "trade" else "none" if e["scope"] == "none" else "view only or trade",
            "query": ",".join(q), "body": ",".join(("{}{}".format(b["name"], "" if b["required"] else "?")) for b in (e.get("body") or [])),
            "description": e["desc"]})
    rows.append({"group": "Tools", "id": "openapi", "method": "GET", "path": "/openapi.json", "url": root + "/openapi.json",
                 "title": "OpenAPI description of every endpoint", "token": "view only or trade", "query": "", "body": "",
                 "description": "The same list as an OpenAPI 3 file for Postman, Swagger, Insomnia or code generators."})
    return rows


def export_endpoints(fmt="csv", base_url="http://localhost:8501"):
    """The endpoint list as csv, md, json or txt. Returns (text, mimetype, file_name)."""
    if fmt not in EXPORT_FORMATS:
        raise ValueError("format must be csv, md, json or txt")
    rows = endpoint_rows(base_url)
    cols = ["group", "method", "path", "url", "title", "token", "query", "body", "description"]
    if fmt == "json":
        text = json.dumps({"api_version": API_VERSION, "base_url": base_url.rstrip("/") + BASE_PATH, "endpoints": rows}, indent=1)
    elif fmt == "txt":
        text = "\n".join("{} {}".format(r["method"], r["url"]) for r in rows) + "\n"
    elif fmt == "md":
        def cell(v):
            return str(v).replace("|", "\\|").replace("\n", " ")
        lines = ["| Method | Path | What it does | Token | Query | Body |", "|---|---|---|---|---|---|"]
        for r in rows:
            lines.append("| {} | `{}` | {} | {} | {} | {} |".format(r["method"], r["path"], cell(r["title"]), r["token"], cell(r["query"]), cell(r["body"])))
        text = "# PSX mobile API endpoints\n\nBase URL: `{}`\n\n".format(base_url.rstrip("/") + BASE_PATH) + "\n".join(lines) + "\n"
    else:
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] for c in cols])
        text = "\ufeff" + buf.getvalue()                                            # BOM so Excel reads the text correctly
    return text, EXPORT_FORMATS[fmt], "psx_mobile_api_endpoints." + fmt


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
            if scope == "trade" and (row.get("scope") or "read") not in TRADE_SCOPES:
                r = jsonify(error="This token is view-only. Create a trade token on the Mobile API page to place orders")
                r.status_code = 403
                return r
            try:
                out = fn(*a, token=row, **kw) if pass_token else fn(*a, **kw)
                return out if isinstance(out, _Response) else jsonify(out)
            except (trading.OrderError, ValueError, KeyError) as e:
                return jsonify(error=str(e)), getattr(e, "status", 400)
        wrapper.__name__ = "m_" + fn.__name__
        return wrapper

    def lim(default=50, hi=200):
        try:
            return max(1, min(int(request.args.get("limit") or default), hi))
        except ValueError:
            raise ValueError("limit must be a number")

    def body():
        return request.get_json(silent=True) or {}

    def off():
        try:
            return max(0, int(request.args.get("offset") or 0))
        except ValueError:
            raise ValueError("offset must be a number")

    from . import gemini_trader, stockview
    try:
        uploads.ensure()                                     # the Uploads folder exists from the first start
    except OSError:
        pass
    base = BASE_PATH
    add = lambda path, fn, ep, methods=("GET",), **kw: app.add_url_rule(base + path, view_func=guarded(fn, **kw), endpoint=ep, methods=list(methods))
    app.add_url_rule(base + "/health", endpoint="m_health", methods=["GET"],
                     view_func=lambda: jsonify({"ok": True, "api": API_VERSION, "time": iso()}))     # public on purpose: no token, no data
    add("/ping", lambda token: {"ok": True, "api": API_VERSION, "time": iso(), "scope": token.get("scope") or "read", "token_name": token["name"]}, "m_ping", pass_token=True)
    add("/profiles", lambda: {"profiles": profiles_summary()}, "m_profiles")
    add("/profiles/<int:pid>", lambda pid: profile_detail(pid), "m_profile")
    add("/profiles/<int:pid>/dashboard", lambda pid: dashboard(pid), "m_dashboard")
    add("/profiles/<int:pid>/holdings", lambda pid: {"holdings": holdings(pid, request.args.get("owner"))}, "m_holdings")
    add("/profiles/<int:pid>/day-range", lambda pid: day_range(pid, request.args.get("owner")), "m_day_range")
    add("/profiles/<int:pid>/trades", lambda pid: {"trades": trades(pid, lim())}, "m_trades")
    add("/profiles/<int:pid>/realized", lambda pid: trading.realized_report(pid, request.args.get("date") or None), "m_realized")
    add("/profiles/<int:pid>/performance", lambda pid: performance.series(pid, request.args.get("period") or "day"), "m_performance")
    add("/profiles/<int:pid>/ledger", lambda pid: ledger.entries(pid, request.args.get("filter") or "all", lim(100, 500), request.args.get("before") or None), "m_ledger")
    add("/stocks", lambda: stocks(request.args.get("q"), lim(20, 100), off()), "m_stocks")
    add("/stocks/<symbol>", lambda symbol: stock(symbol), "m_stock")
    add("/stocks/<symbol>/history", lambda symbol: history(symbol, request.args.get("days") or 120), "m_stock_history")
    add("/stocks/<symbol>/detail", lambda symbol: stockview.view(safe_symbol(symbol)), "m_stock_detail")
    add("/profiles/<int:pid>/orders/preview", lambda pid: preview_order(pid, request.args.get("symbol"), request.args.get("side"), request.args.get("shares")), "m_preview")
    add("/profiles/<int:pid>/orders", lambda pid, token: place(pid, token, body()), "m_order", methods=("POST",), scope="trade", pass_token=True)
    add("/profiles/<int:pid>/price-orders", lambda pid: {"orders": priceorders.list_orders(pid, request.args.get("status") or "waiting")}, "m_po_list")
    add("/profiles/<int:pid>/price-orders/check", lambda pid: po_check(pid, request.args.get("symbol"), request.args.get("side"), request.args.get("shares"), request.args.get("price")), "m_po_check")
    add("/profiles/<int:pid>/price-orders", lambda pid, token: po_create(pid, token, body()), "m_po_create", methods=("POST",), scope="trade", pass_token=True)
    add("/profiles/<int:pid>/price-orders/<int:order_id>", lambda pid, order_id: {"order": priceorders.cancel(pid, order_id, "Cancelled through the API")}, "m_po_cancel", methods=("DELETE",), scope="trade")
    add("/notifications", lambda token: notifications(int(request.args["profile_id"]) if request.args.get("profile_id") else None,
                                                      int(request.args.get("after") or 0), lim(30, 100), token["id"]), "m_notifications", pass_token=True)
    add("/push/register", lambda token: push.register(token["id"], body()), "m_push_reg", methods=("POST",), pass_token=True)
    add("/push/register", lambda token: push.unregister(token["id"], body()), "m_push_unreg", methods=("DELETE",), pass_token=True)
    add("/price-alerts", lambda token: {"alerts": pricealerts.list_alerts(token["id"], request.args.get("status") or "active", lim(100, 500))}, "m_pa_list", pass_token=True)
    add("/price-alerts", lambda token: pricealerts.create(token["id"], body()), "m_pa_create", methods=("POST",), pass_token=True)
    add("/price-alerts/<int:alert_id>", lambda token, alert_id: pricealerts.cancel(token["id"], alert_id), "m_pa_cancel", methods=("DELETE",), pass_token=True)
    add("/uploads", lambda token: upload_post(token), "m_upload", methods=("POST",), pass_token=True)
    add("/uploads", lambda token: upload_list(token, lim(50, 200), off()), "m_upload_list", pass_token=True)
    add("/uploads/<name>", lambda token, name: upload_get(token, name), "m_upload_get", pass_token=True)
    add("/uploads/<name>", lambda token, name: upload_delete(token, name), "m_upload_delete", methods=("DELETE",), pass_token=True)
    add("/profiles/<int:pid>/ai/snapshot", lambda pid: gemini_trader.build_snapshot(pid), "m_ai_snapshot")
    add("/profiles/<int:pid>/ai/decisions", lambda pid, token: gemini_trader.apply_decisions(
        pid, body(), actor="GEMINI", allow_manual_scope=(token.get("scope") in ("trade", "trade_agent")), enforce_budget=True
    ), "m_ai_decisions", methods=("POST",), scope="trade", pass_token=True)
    add("/openapi.json", lambda: openapi(request.host_url), "m_openapi")
