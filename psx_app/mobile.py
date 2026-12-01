"""Read-only JSON API for a mobile app (/api/m/v1/...), secured with revocable bearer tokens.

The dashboard issues tokens (Autopilot & WAHA Settings > Mobile app access). A token only allows GET requests that read
data: it can never place orders, change settings or reach the dashboard's own endpoints. Tokens are stored as SHA-256
hashes, so the server cannot show them again after creation.
"""
import hashlib
import json
import secrets
import time
from flask import jsonify, request
from . import db, trading, timeline, ledger, universe, scanner
from .util import iso, pkr, parse_iso, now_pkt

API_VERSION = 1
MAX_TOKENS = 10
MAX_FAILS, LOCK_SECONDS = 10, 15 * 60
_fails = {}


def _hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def create_token(name):
    name = (name or "").strip()[:40]
    if not name:
        raise trading.OrderError("Give the token a name, for example 'My phone'")
    if db.row("SELECT COUNT(*) n FROM api_tokens WHERE revoked=0")["n"] >= MAX_TOKENS:
        raise trading.OrderError(f"At most {MAX_TOKENS} active tokens. Revoke one first")
    tok = "psx_" + secrets.token_urlsafe(32)
    with db.tx() as c:
        cur = c.execute("INSERT INTO api_tokens(name,token_hash,prefix,created) VALUES(?,?,?,?)", (name, _hash(tok), tok[:8], iso()))
    db.log_event(0, "system", f"Mobile app token created: {name}")
    return {"id": cur.lastrowid, "name": name, "token": tok}


def list_tokens():
    return db.rows("SELECT id,name,prefix,created,last_used,revoked FROM api_tokens ORDER BY id DESC")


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


# ---------------- routes ----------------
def register(app):
    def deny(msg, code):
        r = jsonify(error=msg)
        r.status_code = code
        r.headers["WWW-Authenticate"] = 'Bearer realm="psx"'
        return r

    def guarded(fn):
        def wrapper(*a, **kw):
            ip = request.remote_addr or "?"
            f = _fails.get(ip, {"n": 0, "until": 0})
            if f["until"] > time.time():
                return deny("Too many failed attempts. Try again later", 429)
            h = request.headers.get("Authorization", "")
            tok = h[7:].strip() if h.lower().startswith("bearer ") else ""
            if not verify(tok):
                f["n"] += 1
                if f["n"] >= MAX_FAILS:
                    f = {"n": 0, "until": time.time() + LOCK_SECONDS}
                _fails[ip] = f
                return deny("Invalid or revoked token", 401)
            _fails.pop(ip, None)
            try:
                return jsonify(fn(*a, **kw))
            except (trading.OrderError, ValueError, KeyError) as e:
                return jsonify(error=str(e)), 400
        wrapper.__name__ = "m_" + fn.__name__
        return wrapper

    def lim(default=50, hi=200):
        try:
            return max(1, min(int(request.args.get("limit") or default), hi))
        except ValueError:
            raise ValueError("limit must be a number")

    base = "/api/m/v1"
    app.add_url_rule(base + "/ping", view_func=guarded(lambda: {"ok": True, "api": API_VERSION, "time": iso()}), endpoint="m_ping")
    app.add_url_rule(base + "/profiles", view_func=guarded(lambda: {"profiles": profiles_summary()}), endpoint="m_profiles")
    app.add_url_rule(base + "/profiles/<int:pid>/dashboard", view_func=guarded(lambda pid: dashboard(pid)), endpoint="m_dashboard")
    app.add_url_rule(base + "/profiles/<int:pid>/holdings", view_func=guarded(lambda pid: {"holdings": holdings(pid)}), endpoint="m_holdings")
    app.add_url_rule(base + "/profiles/<int:pid>/trades", view_func=guarded(lambda pid: {"trades": trades(pid, lim())}), endpoint="m_trades")
    app.add_url_rule(base + "/profiles/<int:pid>/ledger", view_func=guarded(
        lambda pid: ledger.entries(pid, request.args.get("filter") or "all", lim(100, 500), request.args.get("before") or None)), endpoint="m_ledger")
    app.add_url_rule(base + "/notifications", view_func=guarded(
        lambda: notifications(int(request.args["profile_id"]) if request.args.get("profile_id") else None,
                              int(request.args.get("after") or 0), lim(30, 100))), endpoint="m_notifications")
