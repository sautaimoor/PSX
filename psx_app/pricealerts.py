"""Price alerts for the phone: tell me when a stock rises or falls to a price, or moves by a percentage.

An alert belongs to the token (phone) that made it. The scheduler checks every active alert right after each quote refresh,
and only against a fresh quote. When one fires it writes a `pricealert` event, which appears in that phone's notification feed
(/notifications), so the app learns about it on its next poll.

Kinds:  above     the price rises to or past a level           (needs price)
        below     the price falls to or below a level          (needs price)
        rise_pct  the price rises by pct % from where it was when the alert was made   (needs pct)
        fall_pct  the price falls by pct % from where it was when the alert was made   (needs pct)
An alert fires once and is finished, unless repeat is true. A repeating level alert fires again only after the price has gone
back across the level; a repeating percent alert measures from the price at which it last fired.
"""
import re
import threading
from . import db
from .util import age_minutes, iso, pkr, safe_symbol, to_p

KINDS = ("above", "below", "rise_pct", "fall_pct")
STATUSES = ("active", "triggered", "cancelled")
MAX_ACTIVE_PER_TOKEN = 50
STALE_QUOTE_MIN = 20                       # never act on a quote older than this
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_\-]{8,64}")
_lock = threading.Lock()


def _fmt(p):
    return f"{pkr(p):,.2f}"


def _view(a, price_p=None):
    k = a["kind"]
    rule = {"above": f"rises to PKR {_fmt(a['target_p'])} or more" if a["target_p"] else "",
            "below": f"falls to PKR {_fmt(a['target_p'])} or less" if a["target_p"] else "",
            "rise_pct": f"rises {a['pct']:g}% from PKR {_fmt(a['ref_p'])}" if a["ref_p"] else "",
            "fall_pct": f"falls {a['pct']:g}% from PKR {_fmt(a['ref_p'])}" if a["ref_p"] else ""}[k]
    return {"id": a["id"], "symbol": a["symbol"], "kind": k, "price": pkr(a["target_p"]) if a["target_p"] else None, "pct": a["pct"],
            "reference_price": pkr(a["ref_p"]) if a["ref_p"] else None, "repeat": bool(a["repeat"]), "status": a["status"],
            "waiting_to_rearm": bool(a["status"] == "active" and not a["armed"]),
            "profile_id": a["profile_id"] or None, "note": a["note"] or "", "created": a["created"], "fires": a["fires"] or 0,
            "last_fired": a["last_fired"], "last_price": pkr(a["last_price_p"]) if a["last_price_p"] else None,
            "current_price": pkr(price_p) if price_p else None, "rule": f"Tell me when {a['symbol']} {rule}"}


def _price(symbol):
    r = db.row("SELECT price_p FROM companies WHERE symbol=?", (symbol,))
    return r["price_p"] if r and r["price_p"] else 0


def create(token_id, body):
    """Make an alert for the token (phone). Retrying with the same client_id returns the alert already made."""
    cid = str(body.get("client_id") or "")
    if not CLIENT_ID_RE.fullmatch(cid):
        raise ValueError("client_id is required: 8-64 letters, digits, - or _. Make a new one for each alert and reuse it only to retry that same alert")
    old = db.row("SELECT * FROM price_alerts WHERE token_id IS ? AND client_id=?", (token_id, cid))
    if old:
        return dict(alert=_view(old, _price(old["symbol"])), duplicate=True)
    symbol = safe_symbol(body.get("symbol"))
    comp = db.row("SELECT symbol, price_p FROM companies WHERE symbol=?", (symbol,))
    if not comp:
        raise ValueError(f"{symbol} is not a listed stock here. Find it with GET /stocks?q=")
    kind = str(body.get("kind") or "").lower()
    if kind not in KINDS:
        raise ValueError("kind must be above, below, rise_pct or fall_pct")
    now_p = comp["price_p"] or 0
    target_p = pct = ref_p = None
    if kind in ("above", "below"):
        try:
            target_p = to_p(float(body.get("price")))
        except (TypeError, ValueError):
            raise ValueError("price is required for above and below, a number in rupees such as 181.5")
        if not 0 < target_p <= to_p(1_000_000):
            raise ValueError("price must be more than 0 and at most 1,000,000")
        if now_p and kind == "above" and now_p >= target_p:
            raise ValueError(f"{symbol} is already at PKR {_fmt(now_p)}, which is at or above PKR {_fmt(target_p)}. Use a higher price")
        if now_p and kind == "below" and now_p <= target_p:
            raise ValueError(f"{symbol} is already at PKR {_fmt(now_p)}, which is at or below PKR {_fmt(target_p)}. Use a lower price")
    else:
        try:
            pct = round(float(body.get("pct")), 2)
        except (TypeError, ValueError):
            raise ValueError("pct is required for rise_pct and fall_pct, for example 5 for five percent")
        if not 0.1 <= pct <= 100:
            raise ValueError("pct must be between 0.1 and 100")
        if kind == "fall_pct" and pct >= 100:
            raise ValueError("a fall of 100% can never happen; use less than 100")
        if not now_p:
            raise ValueError(f"{symbol} has no price yet, so a percentage cannot be measured. Try again after prices load")
        ref_p = now_p
    pid = body.get("profile_id")
    if pid not in (None, "", 0):
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            raise ValueError("profile_id must be a number")
        if not db.row("SELECT 1 FROM profiles WHERE id=?", (pid,)):
            raise ValueError("That profile does not exist")
    else:
        pid = 0
    note = str(body.get("note") or "").strip()[:120]
    with _lock:
        if db.row("SELECT COUNT(*) n FROM price_alerts WHERE token_id IS ? AND status='active'", (token_id,))["n"] >= MAX_ACTIVE_PER_TOKEN:
            raise ValueError(f"At most {MAX_ACTIVE_PER_TOKEN} active price alerts per phone. Cancel one first")
        with db.tx() as c:
            cur = c.execute("INSERT INTO price_alerts(token_id,client_id,profile_id,symbol,kind,target_p,pct,ref_p,repeat,armed,status,note,created) "
                            "VALUES(?,?,?,?,?,?,?,?,?,1,'active',?,?)",
                            (token_id, cid, pid, symbol, kind, target_p, pct, ref_p, 1 if body.get("repeat") in (True, 1, "1", "true", "True") else 0, note, iso()))
    return dict(alert=_view(db.row("SELECT * FROM price_alerts WHERE id=?", (cur.lastrowid,)), now_p), duplicate=False)


def list_alerts(token_id=None, status="active", limit=100):
    """token_id None = every phone (for the web page)."""
    if status not in STATUSES + ("all",):
        raise ValueError("status must be active, triggered, cancelled or all")
    q, args = "SELECT * FROM price_alerts WHERE 1=1", []
    if token_id is not None:
        q += " AND token_id IS ?"
        args.append(token_id)
    if status != "all":
        q += " AND status=?"
        args.append(status)
    rows = db.rows(q + " ORDER BY id DESC LIMIT ?", args + [max(1, min(int(limit), 500))])
    return [_view(r, _price(r["symbol"])) for r in rows]


def cancel(token_id, alert_id):
    a = db.row("SELECT * FROM price_alerts WHERE id=? AND token_id IS ?", (alert_id, token_id))
    if not a:
        raise ValueError("Price alert not found")
    if a["status"] == "active":
        with db.tx() as c:
            c.execute("UPDATE price_alerts SET status='cancelled' WHERE id=? AND status='active'", (alert_id,))
        a = db.row("SELECT * FROM price_alerts WHERE id=?", (alert_id,))
    return dict(alert=_view(a, _price(a["symbol"])))


def _hit(a, price_p):
    k = a["kind"]
    if k == "above":
        return price_p >= a["target_p"]
    if k == "below":
        return price_p <= a["target_p"]
    if k == "rise_pct":
        return price_p >= a["ref_p"] * (1 + a["pct"] / 100.0)
    return price_p <= a["ref_p"] * (1 - a["pct"] / 100.0)


def _message(a, price_p):
    now = f"PKR {_fmt(price_p)}"
    if a["kind"] == "above":
        return f"{a['symbol']} rose to {now} (your alert: PKR {_fmt(a['target_p'])} or more)", "up"
    if a["kind"] == "below":
        return f"{a['symbol']} fell to {now} (your alert: PKR {_fmt(a['target_p'])} or less)", "down"
    chg = (price_p / a["ref_p"] - 1) * 100
    word, d = ("rose", "up") if a["kind"] == "rise_pct" else ("fell", "down")
    return f"{a['symbol']} {word} {abs(chg):.1f}% to {now} (from PKR {_fmt(a['ref_p'])}; your alert: {a['pct']:g}%)", d


def run_checks():
    """Fire every active alert whose price condition is met, on a fresh quote. Safe to call often. Returns how many fired."""
    if not _lock.acquire(blocking=False):
        return 0
    fired = 0
    try:
        for a in db.rows("SELECT * FROM price_alerts WHERE status='active' ORDER BY id"):
            comp = db.row("SELECT price_p, quote_updated FROM companies WHERE symbol=?", (a["symbol"],))
            if not comp or not comp["price_p"]:
                continue
            age = age_minutes(comp["quote_updated"])
            if age is None or age > STALE_QUOTE_MIN:
                continue
            price_p = comp["price_p"]
            if not a["armed"]:                                       # a repeating level alert waits for the price to go back across the level
                back = price_p < a["target_p"] if a["kind"] == "above" else price_p > a["target_p"]
                if back:
                    with db.tx() as c:
                        c.execute("UPDATE price_alerts SET armed=1 WHERE id=? AND status='active'", (a["id"],))
                continue
            if not _hit(a, price_p):
                continue
            msg, direction = _message(a, price_p)
            if a["repeat"]:
                level = a["kind"] in ("above", "below")
                sql, args = ("UPDATE price_alerts SET fires=fires+1,last_fired=?,last_price_p=?,armed=0 WHERE id=? AND status='active' AND armed=1", (iso(), price_p, a["id"])) if level \
                    else ("UPDATE price_alerts SET fires=fires+1,last_fired=?,last_price_p=?,ref_p=? WHERE id=? AND status='active' AND armed=1", (iso(), price_p, price_p, a["id"]))
            else:
                sql, args = ("UPDATE price_alerts SET fires=fires+1,last_fired=?,last_price_p=?,status='triggered' WHERE id=? AND status='active' AND armed=1", (iso(), price_p, a["id"]))
            with db.tx() as c:
                if c.execute(sql, args).rowcount != 1:
                    continue                                          # cancelled or fired by someone else in the meantime
            db.log_event(a["profile_id"] or 0, "pricealert", msg,
                         {"alert_id": a["id"], "token_id": a["token_id"], "symbol": a["symbol"], "kind": a["kind"], "direction": direction,
                          "price": pkr(price_p), "target": pkr(a["target_p"]) if a["target_p"] else None, "pct": a["pct"], "note": a["note"] or ""})
            fired += 1
    finally:
        _lock.release()
    return fired
