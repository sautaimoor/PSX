"""Price orders for manual trading: "buy or sell this stock when the price reaches X".

They are day orders. The price is checked against today's PSX price limits (the circuit-breaker band fixed at the open);
a price outside the band can never be reached today, so the user gets a caution and must confirm. Every minute the scheduler
compares waiting orders with the latest quote; when the price has reached the level the order is placed at the current price
as a normal MANUAL order, so the stock stays "manual" and Auto-buy and Asad leave it alone.
Quotes refresh every few minutes, so a fill can be a little better or worse than the level (like a real market order)."""
import logging
import threading
from datetime import timedelta
from . import charges, db, trading, ranges, market, config
from .trading import OrderError
from .util import iso, now_pkt, parse_iso, pkr, safe_symbol, to_p, age_minutes

log = logging.getLogger("psx.priceorders")
MAX_WAITING = 20
BAND_PCT = 7.5                    # PSX daily price limit, used only when the page cannot be read
STALE_QUOTE_MIN = 20              # never act on a quote older than this
NEAR_PCT = 0.1                    # closer than this to the price now counts as "right at the price"
_run_lock = threading.Lock()


class NeedsConfirm(OrderError):
    """The price is outside today's range. The caller must repeat the request with confirm=true."""

    def __init__(self, msg, check):
        super().__init__(msg)
        self.check = check


# ---------------------------------------------------------------- helpers
def _fmt(x):
    return format(x, ",.2f")


def _windows_end(day):
    wins = (db.get_setting("market_windows") or {}).get(str(day.weekday()), [])
    return max((b for _a, b in wins), default=None)


def _day_over(now, expires):
    """True once the trading day an order was made for has finished."""
    d = now.date().isoformat()
    if d > expires:
        return True
    if d < expires or market.is_open(now):
        return False
    end = _windows_end(now)
    return end is None or now.strftime("%H:%M") > end


def _expiry(now):
    """The trading day the order is good for: today while the market is open (or still to open today), else the next trading day."""
    if market.is_open(now):
        return now.date().isoformat()
    nxt = market.next_open(now)
    return (nxt or (now + timedelta(days=1))).date().isoformat()


def _band(symbol, comp, now):
    """(circuit {low, high}, day {low, high}|None, estimated?, source). While the market is closed the next session's band is
    worked out from the last close, because PSX sets it again at the open."""
    price = comp["price_p"] / 100.0
    r = {}
    try:
        r = ranges.get_ranges(symbol)
    except Exception as e:
        log.info("range lookup failed for %s: %s", symbol, e)
    day = r.get("day")
    if market.is_open(now):
        circ = r.get("circuit")
        if circ and circ["high"] > circ["low"]:
            return circ, day, False, r.get("source")
        chg = comp["change_pct"] or 0.0
        ldcp = price / (1 + chg / 100.0)
        return {"low": round(ldcp * (1 - BAND_PCT / 100), 2), "high": round(ldcp * (1 + BAND_PCT / 100), 2)}, day, True, "estimated from yesterday's close"
    return {"low": round(price * (1 - BAND_PCT / 100), 2), "high": round(price * (1 + BAND_PCT / 100), 2)}, None, True, "next session, estimated from the last close"


def _direction(price_p, now_p):
    return "now" if price_p == now_p else "down" if price_p < now_p else "up"


def _when(side, direction, price):
    if direction == "now":
        return f"{side.title()} at the next price check (this is the current price)"
    return f"{side.title()} when the price {'falls to PKR ' + _fmt(price) + ' or lower' if direction == 'down' else 'rises to PKR ' + _fmt(price) + ' or higher'}"


def _kind(side, direction):
    return {("BUY", "down"): "buy the dip", ("BUY", "up"): "buy on a rise", ("SELL", "up"): "take profit", ("SELL", "down"): "stop loss"}.get((side, direction), "now")


def range_info(symbol, now=None):
    """Today's price limits and day range for one stock, for showing beside the price box. Nothing is saved."""
    now = now or now_pkt()
    symbol = safe_symbol(symbol)
    comp = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if not comp or not comp["price_p"]:
        raise OrderError(f"No price available for {symbol} yet")
    circ, day, estimated, source = _band(symbol, comp, now)
    return {"symbol": symbol, "name": comp["name"], "price_now": pkr(comp["price_p"]), "change_pct": comp["change_pct"],
            "range": {"circuit": circ, "day": day, "estimated": estimated, "source": source, "market_open": market.is_open(now)}, "expires": _expiry(now)}


# ---------------------------------------------------------------- check (no side effects)
def check(pid, symbol, side, shares, price, now=None):
    """Everything the user should know before setting the order: today's range, when it would fire, cautions. Nothing is saved."""
    now = now or now_pkt()
    symbol, side = safe_symbol(symbol), (side or "").upper()
    try:
        shares = int(shares)
        price = round(float(price), 2)
    except (TypeError, ValueError):
        raise OrderError("Shares must be a whole number and the price a number")
    if side not in ("BUY", "SELL") or shares <= 0 or price <= 0:
        raise OrderError("A price order needs BUY or SELL, a positive number of shares and a price above zero")
    p = trading.get_profile(pid)
    comp = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if not comp:
        raise OrderError(f"{symbol} is not in the discovered universe (run discovery first)")
    if not comp["price_p"]:
        raise OrderError(f"No price available for {symbol} yet")
    held = db.row("SELECT shares FROM holdings WHERE profile_id=? AND symbol=?", (pid, symbol))
    nheld = held["shares"] if held else 0
    if side == "SELL" and shares > nheld:
        raise OrderError(f"You hold {nheld:,} shares of {symbol}, so you cannot set a sell order for {shares:,}")
    if side == "BUY" and p["shariah_only"] and comp["shariah"] != "Islamic":
        raise OrderError(f"{symbol} is not confirmed Shariah-compliant ({comp['shariah']}); this profile is Shariah-only")
    waiting = db.rows("SELECT * FROM price_orders WHERE profile_id=? AND status IN ('pending','filling')", (pid,))
    if len(waiting) >= MAX_WAITING:
        raise OrderError(f"You already have {MAX_WAITING} waiting price orders. Cancel some first")
    now_p, price_p = comp["price_p"], to_p(price)
    price_now = pkr(now_p)
    direction = _direction(price_p, now_p)
    circ, day, estimated, source = _band(symbol, comp, now)
    gross = shares * price
    est_fee = charges.total(side, shares, price_p) / 100.0
    out = {"symbol": symbol, "name": comp["name"], "side": side, "shares": shares, "price": price, "price_now": price_now, "direction": direction,
           "kind": _kind(side, direction), "fires_when": _when(side, direction, price), "away_pct": round((price / price_now - 1) * 100, 2),
           "range": {"circuit": circ, "day": day, "estimated": estimated, "source": source, "market_open": market.is_open(now)},
           "expires": _expiry(now), "estimate": {"gross": round(gross, 2), "fee": round(est_fee, 2), "total": round(gross + est_fee if side == "BUY" else gross - est_fee, 2)},
           "cautions": [], "notes": [], "needs_confirm": False}
    cau, notes = out["cautions"], out["notes"]
    label = "next session's" if not out["range"]["market_open"] else "today's"
    if price > circ["high"]:
        cau.append({"code": "outside_range", "confirm": True,
                    "text": f"PKR {_fmt(price)} is above {label} upper limit (PKR {_fmt(circ['high'])}). The price cannot go that high, so this order will not fire."})
    elif price < circ["low"]:
        cau.append({"code": "outside_range", "confirm": True,
                    "text": f"PKR {_fmt(price)} is below {label} lower limit (PKR {_fmt(circ['low'])}). The price cannot go that low, so this order will not fire."})
    out["needs_confirm"] = any(c["confirm"] for c in cau)
    if abs(out["away_pct"]) <= NEAR_PCT and direction != "now":
        cau.append({"code": "at_price", "confirm": False, "text": "This is almost exactly the current price, so it will fire at the next price check."})
    if direction == "now":
        cau.append({"code": "at_price", "confirm": False, "text": "This is the current price, so it will fire at the next price check. To trade right now, use a normal order."})
    if side == "BUY" and gross + est_fee > p["cash_p"] / 100.0:
        cau.append({"code": "no_cash", "confirm": False, "text": f"You have PKR {_fmt(p['cash_p'] / 100.0)} cash now but this would cost about PKR {_fmt(gross + est_fee)}. "
                                                                  "It will fail when it fires unless you have enough cash by then."})
    if side == "SELL":
        also = sum(o["shares"] for o in waiting if o["symbol"] == symbol and o["side"] == "SELL" and circ["low"] <= pkr(o["price_p"]) <= circ["high"])
        if also + shares > nheld:
            cau.append({"code": "oversold", "confirm": False, "text": f"Together with your other waiting sell orders for {symbol} this is more than the {nheld:,} shares you hold. The later one will fail."})
    if day and not out["needs_confirm"] and direction != "now" and not (day["low"] <= price <= day["high"]):
        notes.append(f"The price has not traded at PKR {_fmt(price)} yet today (day range so far PKR {_fmt(day['low'])} to {_fmt(day['high'])}), but it is inside today's limits, so it can still happen.")
    if not out["range"]["market_open"]:
        notes.append("The market is closed. The order waits for the next trading day and is cancelled at that day's close if it has not fired.")
    if estimated:
        notes.append(f"The limits are {source}; the exact figures could not be read from PSX right now.")
    notes.append("Prices are checked every few minutes while the market is open. The order is placed at the price then, which can be a little better or worse than your level.")
    return out


# ---------------------------------------------------------------- views
def view(o, comp=None):
    comp = comp or db.row("SELECT name, price_p FROM companies WHERE symbol=?", (o["symbol"],)) or {}
    price, now_p = pkr(o["price_p"]), pkr(comp.get("price_p")) if comp.get("price_p") else None
    return {"id": o["id"], "symbol": o["symbol"], "name": comp.get("name"), "side": o["side"], "shares": o["shares"], "price": price,
            "direction": o["direction"], "kind": _kind(o["side"], o["direction"]), "fires_when": _when(o["side"], o["direction"], price),
            "status": o["status"], "price_now": now_p, "away_pct": round((price / now_p - 1) * 100, 2) if now_p else None,
            "created": o["created"], "expires": o["expires"], "note": o["note"], "trade_id": o["trade_id"], "filled_at": o["filled_at"],
            "source": o["source"], "reason": o["reason"] or ""}


def get(pid, oid):
    o = db.row("SELECT * FROM price_orders WHERE id=? AND profile_id=?", (oid, pid))
    if not o:
        raise OrderError(f"Price order {oid} was not found in this profile")
    return o


def list_orders(pid, status="waiting"):
    """status: waiting (default) | all (waiting plus the last 50 finished) """
    if status == "waiting":
        rows = db.rows("SELECT * FROM price_orders WHERE profile_id=? AND status IN ('pending','filling') ORDER BY id DESC", (pid,))
    else:
        rows = db.rows("SELECT * FROM price_orders WHERE profile_id=? ORDER BY id DESC LIMIT 60", (pid,))
    return [view(o) for o in rows]


# ---------------------------------------------------------------- create / cancel
def create(pid, symbol, side, shares, price, confirm=False, source="dashboard", client_id=None, reason="", now=None):
    now = now or now_pkt()
    cid = (client_id or "").strip() or None
    symbol, side = safe_symbol(symbol), (side or "").upper()
    if cid:
        prior = db.row("SELECT * FROM price_orders WHERE profile_id=? AND client_id=?", (pid, cid))
        if prior:
            same = (prior["symbol"], prior["side"], prior["shares"], prior["price_p"]) == (symbol, side, int(shares), to_p(round(float(price), 2)))
            if not same:
                raise OrderError("This client_id was already used for a different price order. Use a new client_id for a new order")
            return {"order": view(prior), "check": None, "replayed": True}
    chk = check(pid, symbol, side, shares, price, now)
    if chk["needs_confirm"] and not confirm:
        raise NeedsConfirm("Caution: " + " ".join(c["text"] for c in chk["cautions"] if c["confirm"]) +
                           " Send confirm=true (tick the box) to set it anyway; it will be cancelled at the end of the day.", chk)
    reason = " ".join(str(reason or "").split())[:200]
    now_p = db.row("SELECT price_p FROM companies WHERE symbol=?", (symbol,))["price_p"]
    p = trading.get_profile(pid)
    with db.tx() as c:
        cur = c.execute("INSERT INTO price_orders(profile_id,symbol,side,shares,price_p,direction,price_at_create_p,status,created,expires,source,reason,client_id,epoch) "
                        "VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)",
                        (pid, symbol, side, int(shares), to_p(round(float(price), 2)), chk["direction"], now_p, iso(now), chk["expires"], source, reason, cid, p["epoch"]))
        oid = cur.lastrowid
    db.log_event(pid, "user", f"Set a price order #{oid}: {chk['fires_when']} - {int(shares):,} {symbol}" + (" (outside the day's range, confirmed)" if chk["needs_confirm"] else ""))
    return {"order": view(get(pid, oid)), "check": chk, "replayed": False}


def cancel(pid, oid, why="Cancelled by you"):
    o = get(pid, oid)
    if o["status"] not in ("pending", "filling"):
        raise OrderError(f"Price order {oid} is already {o['status']}")
    with db.tx() as c:
        n = c.execute("UPDATE price_orders SET status='cancelled', note=? WHERE id=? AND status='pending'", (why, oid)).rowcount
    if not n:
        raise OrderError(f"Price order {oid} is being filled right now and cannot be cancelled")
    db.log_event(pid, "user", f"Cancelled price order #{oid} ({o['side']} {o['shares']:,} {o['symbol']})")
    return view(get(pid, oid))


# ---------------------------------------------------------------- the checker (called every minute by the scheduler)
def _notify(pid, text):
    try:
        from . import waha
        if trading.get_profile(pid)["whatsapp_on"] and not db.get_setting("whatsapp_scheduled_only"):
            waha.send_text(text)
    except Exception as e:
        log.info("price order WhatsApp not sent: %s", e)


def _reconcile(now):
    """An order left 'filling' by a crash: if its trade exists it is filled, otherwise tell the user."""
    for o in db.rows("SELECT * FROM price_orders WHERE status='filling'"):
        since = parse_iso(o["filled_at"] or o["created"] or "")
        if since and (now - since).total_seconds() < 120:
            continue
        t = db.row("SELECT id FROM trades WHERE profile_id=? AND reason LIKE ? ORDER BY id DESC LIMIT 1", (o["profile_id"], f"Price order #{o['id']}:%"))
        with db.tx() as c:
            if t:
                c.execute("UPDATE price_orders SET status='filled', trade_id=? WHERE id=?", (t["id"], o["id"]))
            else:
                c.execute("UPDATE price_orders SET status='failed', note='Interrupted while filling. Check the trade history' WHERE id=?", (o["id"],))


def run_checks(now=None):
    """Expire finished days, then fire every waiting order whose price has been reached. Safe to call often."""
    if not _run_lock.acquire(blocking=False):
        return 0
    fired = 0
    try:
        now = now or now_pkt()
        _reconcile(now)
        for o in db.rows("SELECT * FROM price_orders WHERE status='pending' ORDER BY id"):
            if _day_over(now, o["expires"]):
                with db.tx() as c:
                    c.execute("UPDATE price_orders SET status='expired', note='Not reached before the end of the trading day' WHERE id=? AND status='pending'", (o["id"],))
                db.log_event(o["profile_id"], "priceorder", f"Price order #{o['id']} expired: {o['side']} {o['shares']:,} {o['symbol']} at PKR {_fmt(pkr(o['price_p']))} was not reached today")
                continue
            if not market.is_open(now):
                continue
            comp = db.row("SELECT * FROM companies WHERE symbol=?", (o["symbol"],))
            if not comp or not comp["price_p"]:
                continue
            age = age_minutes(comp["quote_updated"])
            if age is None or age > STALE_QUOTE_MIN:
                continue                                          # never trade on an old quote
            hit = (comp["price_p"] <= o["price_p"] if o["direction"] == "down" else comp["price_p"] >= o["price_p"] if o["direction"] == "up" else True)
            if hit:
                fired += _fire(o, now)
    finally:
        _run_lock.release()
    return fired


def _fire(o, now):
    with db.tx() as c:                                            # claim it: only one runner can fill an order
        n = c.execute("UPDATE price_orders SET status='filling', filled_at=? WHERE id=? AND status='pending'", (iso(now), o["id"])).rowcount
    if not n:
        return 0
    word = "fell to or below" if o["direction"] == "down" else "rose to or above" if o["direction"] == "up" else "was at"
    why = f"Price order #{o['id']}: {o['side']} when the price {word} {_fmt(pkr(o['price_p']))}" + (f" ({o['reason']})" if o["reason"] else "")
    try:
        t = trading.place_order(o["profile_id"], o["symbol"], o["side"], o["shares"], "MANUAL", why)
    except OrderError as e:
        msg = str(e)
        if "circuit limit" in msg:                                # it cannot fill at the limit right now: keep waiting
            with db.tx() as c:
                c.execute("UPDATE price_orders SET status='pending', filled_at=NULL, note=? WHERE id=?", (msg, o["id"]))
            return 0
        with db.tx() as c:
            c.execute("UPDATE price_orders SET status='failed', note=? WHERE id=?", (msg, o["id"]))
        db.log_event(o["profile_id"], "alert", f"Price order #{o['id']} could not be filled: {msg}", {"children": [{"t": msg, "k": "warn"}]})
        _notify(o["profile_id"], f"PSX Advisor: price order #{o['id']} ({o['side']} {o['shares']:,} {o['symbol']}) reached its price but could not be filled: {msg}")
        return 0
    except Exception as e:                                        # unexpected: do not leave it claimed, and do not retry blindly
        log.exception("price order %s failed", o["id"])
        with db.tx() as c:
            c.execute("UPDATE price_orders SET status='failed', note=? WHERE id=?", (f"Unexpected error: {e}", o["id"]))
        return 0
    with db.tx() as c:
        c.execute("UPDATE price_orders SET status='filled', trade_id=?, filled_at=?, note=? WHERE id=?",
                  (t["id"], iso(now), f"Filled at PKR {_fmt(t['price'])}", o["id"]))
    verb = "Bought" if o["side"] == "BUY" else "Sold"
    db.log_event(o["profile_id"], "priceorder", f"Price order #{o['id']} filled: {verb} {t['shares']:,} {o['symbol']} at PKR {_fmt(t['price'])}",
                 {"trade_ids": [t["id"]], "children": [{"t": f"Your level was PKR {_fmt(pkr(o['price_p']))}; the price was PKR {_fmt(t['price'])} when it was checked", "k": "info"}]})
    _notify(o["profile_id"], f"PSX Advisor: price order #{o['id']} filled. {verb} {t['shares']:,} {o['symbol']} at PKR {_fmt(t['price'])}.")
    return 1
