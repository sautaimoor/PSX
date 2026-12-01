"""Per-profile money ledger: every movement of cash in or out, with a running balance.

Amounts are signed integer paisa: positive = money into the profile's cash, negative = money out.
Kinds: FUNDING (starting capital), DEPOSIT, WITHDRAWAL, BUY (cost of shares), BUY_FEE, SELL (sale value), SELL_FEE,
RESET (cash restored to the capital base when a profile is reset), ADJUST (only written when upgrading an old database
so the ledger matches the cash balance exactly).
"""
import csv
import io
from decimal import InvalidOperation
from . import db, trading
from .util import to_p, pkr, iso

KINDS = ("FUNDING", "DEPOSIT", "WITHDRAWAL", "BUY", "BUY_FEE", "SELL", "SELL_FEE", "RESET", "ADJUST")
FILTERS = {"all": None, "trades": ("BUY", "SELL"), "fees": ("BUY_FEE", "SELL_FEE"), "cash": ("FUNDING", "DEPOSIT", "WITHDRAWAL", "RESET", "ADJUST")}


def add(c, pid, epoch, kind, amount_p, balance_p, desc, symbol=None, trade_id=None, ts=None):
    """Write one entry using an open transaction `c`. balance_p is the cash balance AFTER this entry."""
    c.execute("INSERT INTO ledger(ts,profile_id,epoch,kind,symbol,trade_id,description,amount_p,balance_p) VALUES(?,?,?,?,?,?,?,?,?)",
              (ts or iso(), pid, epoch, kind, symbol, trade_id, (desc or "")[:300], amount_p, balance_p))


def add_trade(c, pid, epoch, side, symbol, shares, price_p, gross_p, fee_p, bal_before_p, trade_id, source, ts):
    """A trade is two entries: the principal and the commission, so fees are visible on their own."""
    sign = -1 if side == "BUY" else 1
    who = {"MANUAL": "manual", "AUTOPILOT": "autopilot", "GUARDRAIL": "guardrail", "ASAD": "Asad"}.get(source, source.lower())
    desc = f"{'Bought' if side == 'BUY' else 'Sold'} {shares:,} {symbol} @ PKR {pkr(price_p):,.2f} ({who})"
    bal = bal_before_p + sign * gross_p
    add(c, pid, epoch, side, sign * gross_p, bal, desc, symbol, trade_id, ts)
    bal -= fee_p
    add(c, pid, epoch, side + "_FEE", -fee_p, bal, f"Commission on {side.lower()} of {symbol}", symbol, trade_id, ts)
    return bal


def _cash_adjust(pid, delta_p, kind, note):
    p = trading.get_profile(pid)
    with db.tx() as c:
        row = c.execute("SELECT cash_p, start_cash_p, epoch FROM profiles WHERE id=?", (pid,)).fetchone()
        if kind == "WITHDRAWAL" and delta_p < 0 and -delta_p > row["cash_p"]:
            raise trading.OrderError(f"Not enough cash: PKR {pkr(row['cash_p']):,.2f} available")
        if row["start_cash_p"] + delta_p <= 0:
            raise trading.OrderError("The capital base cannot go to zero or below")
        c.execute("UPDATE profiles SET cash_p=cash_p+?, start_cash_p=start_cash_p+? WHERE id=?", (delta_p, delta_p, pid))
        add(c, pid, row["epoch"], kind, delta_p, row["cash_p"] + delta_p, note or ("Cash added" if delta_p > 0 else "Cash withdrawn"))
    verb = "Added" if delta_p > 0 else "Withdrew"
    db.log_event(pid, "user", f"{verb} PKR {abs(pkr(delta_p)):,.2f} {'to' if delta_p > 0 else 'from'} the profile's cash" + (f" ({note})" if note else ""))
    return trading.get_profile(pid)["cash_p"]


def _amount(raw):
    try:
        amt = to_p(raw)
    except (InvalidOperation, TypeError, ValueError):
        raise trading.OrderError("Enter the amount as a number")
    if amt <= 0:
        raise trading.OrderError("Amount must be positive")
    if amt > 10_000_000_000_00:
        raise trading.OrderError("Amount is too large")
    return amt


def deposit(pid, amount_pkr, note=""):
    return _cash_adjust(pid, _amount(amount_pkr), "DEPOSIT", (note or "").strip()[:120])


def withdraw(pid, amount_pkr, note=""):
    return _cash_adjust(pid, -_amount(amount_pkr), "WITHDRAWAL", (note or "").strip()[:120])


def entries(pid, flt="all", limit=100, before_id=None):
    trading.get_profile(pid)
    kinds = FILTERS.get(flt)
    if flt not in FILTERS:
        raise trading.OrderError("Unknown filter")
    q, a = "SELECT * FROM ledger WHERE profile_id=?", [pid]
    if kinds:
        q += " AND kind IN (%s)" % ",".join("?" * len(kinds))
        a += list(kinds)
    if before_id:
        q += " AND id<?"
        a.append(int(before_id))
    rows = db.rows(q + " ORDER BY id DESC LIMIT ?", (*a, limit))
    out = [_fmt(r) for r in rows]
    return {"entries": out, "next_before": out[-1]["id"] if len(out) >= limit else None}


def _fmt(r):
    amt = r["amount_p"]
    return {"id": r["id"], "ts": r["ts"], "kind": r["kind"], "symbol": r["symbol"], "trade_id": r["trade_id"],
            "description": r["description"], "money_in": pkr(amt) if amt > 0 else 0.0, "money_out": pkr(-amt) if amt < 0 else 0.0,
            "amount": pkr(amt), "balance": pkr(r["balance_p"]), "epoch": r["epoch"]}


def summary(pid):
    p = trading.get_profile(pid)
    sums = {r["kind"]: r["s"] for r in db.rows("SELECT kind, SUM(amount_p) s FROM ledger WHERE profile_id=? GROUP BY kind", (pid,))}
    g = lambda k: sums.get(k, 0)
    last = db.row("SELECT balance_p FROM ledger WHERE profile_id=? ORDER BY id DESC LIMIT 1", (pid,))
    open_cost = db.row("SELECT COALESCE(SUM(cost_p),0) s FROM holdings WHERE profile_id=?", (pid,))["s"]
    realized = db.row("SELECT COALESCE(SUM(realized_p),0) s FROM trades WHERE profile_id=?", (pid,))["s"]
    bal = last["balance_p"] if last else 0
    return {
        "capital_in": pkr(g("FUNDING") + g("DEPOSIT")), "funding": pkr(g("FUNDING")), "deposits": pkr(g("DEPOSIT")),
        "withdrawals": pkr(-g("WITHDRAWAL")), "spent_on_buys": pkr(-g("BUY")), "received_from_sells": pkr(g("SELL")),
        "fees": pkr(-(g("BUY_FEE") + g("SELL_FEE"))), "reset_adjustments": pkr(g("RESET") + g("ADJUST")),
        "cash": pkr(p["cash_p"]), "ledger_balance": pkr(bal), "in_open_positions_cost": pkr(open_cost), "realized_pl": pkr(realized),
        "matches": bal == p["cash_p"], "entries": db.row("SELECT COUNT(*) n FROM ledger WHERE profile_id=?", (pid,))["n"]}


def _safe_cell(v):
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s       # stop spreadsheet formula injection


def export_csv(pid):
    p = trading.get_profile(pid)
    rows = db.rows("SELECT * FROM ledger WHERE profile_id=? ORDER BY id", (pid,))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date/time", "Type", "Symbol", "Description", "Money in (PKR)", "Money out (PKR)", "Balance (PKR)"])
    for r in rows:
        f = _fmt(r)
        w.writerow([f["ts"][:19].replace("T", " "), f["kind"], _safe_cell(f["symbol"]), _safe_cell(f["description"]),
                    f"{f['money_in']:.2f}" if f["money_in"] else "", f"{f['money_out']:.2f}" if f["money_out"] else "", f"{f['balance']:.2f}"])
    return p["name"], buf.getvalue()


def backfill(c):
    """Create the ledger for databases that were running before the ledger existed (rebuilt from the trade history)."""
    if c.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]:
        return
    for p in c.execute("SELECT * FROM profiles ORDER BY id").fetchall():
        bal = p["start_cash_p"]
        add(c, p["id"], 0, "FUNDING", bal, bal, "Starting capital", ts=p["created"])
        epoch = 0
        for t in c.execute("SELECT * FROM trades WHERE profile_id=? ORDER BY ts, id", (p["id"],)).fetchall():
            while epoch < t["epoch"]:
                epoch += 1
                if bal != p["start_cash_p"]:
                    add(c, p["id"], epoch, "RESET", p["start_cash_p"] - bal, p["start_cash_p"], "Profile reset: cash restored to the capital base", ts=t["ts"])
                    bal = p["start_cash_p"]
            gross = t["shares"] * t["price_p"]
            bal = add_trade(c, p["id"], t["epoch"], t["side"], t["symbol"], t["shares"], t["price_p"], gross, t["fee_p"], bal, t["id"], t["source"], t["ts"])
        if bal != p["cash_p"]:
            add(c, p["id"], p["epoch"], "ADJUST", p["cash_p"] - bal, p["cash_p"], "Balance adjustment when the ledger was introduced")
