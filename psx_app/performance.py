"""Daily, weekly and monthly performance of one profile, rebuilt from its own trades and cash ledger.

For every trading day since the profile started (or was last reset) we work out what it held at the close:
how much was invested, what those shares were worth, the cash, and so the total value of the money.
Profit and loss that was actually taken (shares sold) is summed over each period.

Closing prices come from the stored daily history; today uses the live price, so the last point always matches the
dashboard's scorecard. A day with no stored close uses the last trade price of that stock on or before it.
"""
import bisect
from datetime import date as _date, timedelta
from . import db, trading, xmlstore
from .util import pkr, to_p, now_pkt

PERIODS = {"day": 30, "week": 26, "month": 24}          # how many periods the chart shows
PERIOD_WORD = {"day": "day", "week": "week", "month": "month"}


def _d(ts):
    return (ts or "")[:10]


def _label(period, start, end):
    s = _date.fromisoformat(start)
    if period == "day":
        return s.strftime("%d %b")
    if period == "week":
        return "Wk " + s.strftime("%d %b")
    return s.strftime("%b %Y")


def _bucket_key(period, ds):
    d = _date.fromisoformat(ds)
    if period == "day":
        return ds
    if period == "week":
        return (d - timedelta(days=d.weekday())).isoformat()
    return ds[:7]


def _dates(start, end):
    """Every weekday from start to end, plus the first and last day even if they fall on a weekend."""
    d0, d1, out = _date.fromisoformat(start), _date.fromisoformat(end), []
    d = d0
    while d <= d1:
        if d.weekday() < 5 or d in (d0, d1):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class _Prices:
    def __init__(self):
        self.bars = {}
        self.live = {}

    def load(self, symbol):
        if symbol not in self.bars:
            try:
                bars, _ = xmlstore.load_history(symbol)
            except Exception:
                bars = []
            bars = sorted(((b["d"], b["c"]) for b in bars if b.get("c")), key=lambda x: x[0])
            self.bars[symbol] = ([x[0] for x in bars], [x[1] for x in bars])
            row = db.row("SELECT price_p FROM companies WHERE symbol=?", (symbol,))
            self.live[symbol] = (row["price_p"] if row and row["price_p"] else 0)

    def at(self, symbol, ds, today, fallback_p):
        self.load(symbol)
        if ds >= today and self.live[symbol]:
            return self.live[symbol]
        days, closes = self.bars[symbol]
        i = bisect.bisect_right(days, ds)
        if i:
            return to_p(closes[i - 1])
        return fallback_p


def series(pid, period="day"):
    if period not in PERIODS:
        raise ValueError("period must be day, week or month")
    p = trading.get_profile(pid)
    today = now_pkt().date().isoformat()
    trades = db.rows("SELECT * FROM trades WHERE profile_id=? AND epoch=? ORDER BY id", (pid, p["epoch"]))
    ledger = db.rows("SELECT ts, kind, amount_p FROM ledger WHERE profile_id=? ORDER BY id", (pid,))
    firsts = [_d(t["ts"]) for t in trades] + [_d(r["ts"]) for r in db.rows("SELECT ts FROM ledger WHERE profile_id=? AND epoch=?", (pid, p["epoch"]))]
    if p["epoch"] <= 1 and p["created"]:
        firsts.append(_d(p["created"]))
    start = min([x for x in firsts if x] or [today])
    start = min(start, today)
    dates = _dates(start, today)

    # cash and capital at the end of each day, worked backwards from where they are now
    after_cash, after_cap = {}, {}
    for r in ledger:
        after_cash[_d(r["ts"])] = after_cash.get(_d(r["ts"]), 0) + r["amount_p"]
        if r["kind"] in ("DEPOSIT", "WITHDRAWAL"):
            after_cap[_d(r["ts"])] = after_cap.get(_d(r["ts"]), 0) + r["amount_p"]
    later_cash = later_cap = 0
    cash_at, cap_at = {}, {}
    for ds in sorted(set(dates), reverse=True):
        cash_at[ds] = p["cash_p"] - later_cash
        cap_at[ds] = p["start_cash_p"] - later_cap
        later_cash += after_cash.get(ds, 0)
        later_cap += after_cap.get(ds, 0)

    prices, pos, last_px, ti = _Prices(), {}, {}, 0
    days = []
    for ds in dates:
        flow = {"bought": 0, "sold": 0, "fees": 0, "rp": 0, "rl": 0, "sells": {}}
        while ti < len(trades) and _d(trades[ti]["ts"]) <= ds:
            t = trades[ti]
            ti += 1
            h = pos.setdefault(t["symbol"], {"shares": 0, "cost": 0})
            last_px[t["symbol"]] = t["price_p"]
            gross = t["shares"] * t["price_p"]
            flow["fees"] += t["fee_p"]
            if t["side"] == "BUY":
                h["shares"] += t["shares"]
                h["cost"] += gross + t["fee_p"]
                flow["bought"] += gross
            else:
                part = h["cost"] if t["shares"] >= h["shares"] else int(round(h["cost"] * t["shares"] / h["shares"]))
                h["shares"] -= t["shares"]
                h["cost"] -= part
                flow["sold"] += gross
                if t["realized_p"] > 0:
                    flow["rp"] += t["realized_p"]
                else:
                    flow["rl"] += -t["realized_p"]
                flow["sells"][t["symbol"]] = flow["sells"].get(t["symbol"], 0) + t["realized_p"]
        invested = value = up = ul = 0
        rows = []
        for sym, h in sorted(pos.items()):
            if h["shares"] <= 0:
                continue
            px = prices.at(sym, ds, today, last_px.get(sym, 0)) or (h["cost"] // h["shares"])
            val = h["shares"] * px
            pl = val - h["cost"]
            invested += h["cost"]
            value += val
            up += max(pl, 0)
            ul += max(-pl, 0)
            rows.append({"symbol": sym, "shares": h["shares"], "invested": pkr(h["cost"]), "value": pkr(val), "pl": pkr(pl),
                         "pl_pct": round(pl / h["cost"] * 100, 2) if h["cost"] else 0.0})
        cash = cash_at[ds]
        equity = cash + value
        days.append({"date": ds, "invested": invested, "value": value, "up": up, "ul": ul, "cash": cash, "equity": equity,
                     "capital": cap_at[ds], "flow": flow, "rows": rows})

    # group into periods: balances come from the last day of the period, profit and loss taken are added up
    groups = {}
    for d in days:
        groups.setdefault(_bucket_key(period, d["date"]), []).append(d)
    keys = sorted(groups)[-PERIODS[period]:]
    out, prev_growth = [], None
    if len(sorted(groups)) > len(keys):                                  # the period before the first one shown, for its change
        pk = sorted(groups)[len(sorted(groups)) - len(keys) - 1]
        prev_growth = groups[pk][-1]["equity"] - groups[pk][-1]["capital"]
    for k in keys:
        g = groups[k]
        last = g[-1]
        rp = sum(x["flow"]["rp"] for x in g)
        rl = sum(x["flow"]["rl"] for x in g)
        sells = {}
        for x in g:
            for s, v in x["flow"]["sells"].items():
                sells[s] = sells.get(s, 0) + v
        growth = last["equity"] - last["capital"]
        change = growth - (prev_growth if prev_growth is not None else 0)
        prev_growth = growth
        out.append({
            "key": k, "label": _label(period, g[0]["date"], last["date"]), "start": g[0]["date"], "end": last["date"],
            "invested": pkr(last["invested"]), "market_value": pkr(last["value"]), "cash": pkr(last["cash"]),
            "equity": pkr(last["equity"]), "capital": pkr(last["capital"]),
            "growth": pkr(growth), "growth_pct": round(growth / last["capital"] * 100, 2) if last["capital"] else 0.0,
            "change": pkr(change),
            "unrealized_profit": pkr(last["up"]), "unrealized_loss": pkr(last["ul"]), "unrealized_net": pkr(last["up"] - last["ul"]),
            "realized_profit": pkr(rp), "realized_loss": pkr(rl), "realized_net": pkr(rp - rl),
            "bought": pkr(sum(x["flow"]["bought"] for x in g)), "sold": pkr(sum(x["flow"]["sold"] for x in g)),
            "fees": pkr(sum(x["flow"]["fees"] for x in g)),
            "positions": last["rows"],
            "sold_stocks": [{"symbol": s, "realized": pkr(v)} for s, v in sorted(sells.items())],
        })
    cur = out[-1] if out else None
    return {
        "profile_id": pid, "profile": p["name"], "period": period, "periods": out, "since": start, "as_of": today,
        "now": ({"equity": cur["equity"], "cash": cur["cash"], "invested": cur["invested"], "market_value": cur["market_value"],
                 "growth": cur["growth"], "growth_pct": cur["growth_pct"]} if cur else None),
        "note": "Rebuilt from your trades and cash ledger using daily closing prices. Realized profit and loss are the net of all charges; "
                "invested includes the buy charges. The last point uses today's live prices.",
    }
