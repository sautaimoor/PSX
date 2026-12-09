"""Scheduled 3x daily WhatsApp updates: ONE message per slot covering every profile.

1. Morning (start, default 09:30):
   Each profile's starting capital, amount invested, current value in stocks, cash, total, and the shares it is trading.
2. Midday update (mid, default 12:30):
   The exact same format refreshed with updated live prices, holdings values, and active shares.
3. Day-end update & summary (end, default 15:30):
   The same format with final updated values and shares, plus the daily summary (today's P&L, trades today, overall P&L).

Rules
- Only on trading days (the weekday has market hours and the date is not a holiday).
- Each slot goes out once per day, at or after its scheduled time. If the app was off at that moment it is still sent
  later until the next slot arrives (and end has a 3-hour grace window), because the numbers are always live.
- A slot is marked as sent only after WhatsApp accepts it. A failed send retries every 5 minutes.
- A start-of-day baseline snapshot is saved even when the morning message is switched off, so the day-end summary
  can report the day's gain/loss cleanly (excluding deposits/withdrawals).
- Simulated money only. Not investment advice.
"""
import logging
from datetime import datetime, timedelta

from . import db, trading, waha, market
from .util import now_pkt, iso, pkr

log = logging.getLogger("psx.digest")

KINDS = ("start", "mid", "end")
RETRY_SEC = 300
END_GRACE_H = 3
BASELINE_GRACE_MIN = 30
DISCLAIMER = "Simulated money. Not investment advice."


# ---------- schedule ----------
def _hm(s, default):
    try:
        h, m = str(s).split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except Exception:
        pass
    return default


def times():
    return (
        _hm(db.get_setting("digest_start_time"), (9, 30)),
        _hm(db.get_setting("digest_mid_time"), (12, 30)),
        _hm(db.get_setting("digest_end_time"), (15, 30)),
    )


def is_trading_day(now=None):
    now = now or now_pkt()
    if now.strftime("%Y-%m-%d") in (db.get_setting("holidays") or []):
        return False
    return bool((db.get_setting("market_windows") or {}).get(str(now.weekday())))


def _at(now, hm):
    return now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)


def due(kind, now=None):
    """True when the `kind` ('start', 'mid', or 'end') message should go out now."""
    now = now or now_pkt()
    if kind not in KINDS or not db.get_setting("digest_%s_on" % kind) or not is_trading_day(now):
        return False
    if db.get_kv("digest_sent_" + kind) == now.strftime("%Y-%m-%d"):
        return False
    st, mi, en = times()
    t_st, t_mi, t_en = _at(now, st), _at(now, mi), _at(now, en)
    if kind == "start":
        cutoff = t_mi if (db.get_setting("digest_mid_on") and t_st < t_mi < t_en) else t_en
        return t_st <= now < max(cutoff, t_st + timedelta(hours=1)) and (t_en <= t_st or now < t_en)
    if kind == "mid":
        return t_mi <= now < max(t_en, t_mi + timedelta(hours=1)) and (t_en <= t_mi or now < t_en)
    return t_en <= now < t_en + timedelta(hours=END_GRACE_H)


# ---------- numbers ----------
def _money(x):
    return "{:,.0f}".format(x)


def _px(x):
    return "{:,.2f}".format(x)


def _signed(x):
    return "{}{}".format("+" if x > 0 else ("-" if x < 0 else ""), _money(abs(x)))


def _pct(x):
    return "{}{:.2f}%".format("+" if x > 0 else "", x)


def _pct1(x):
    return "{}{:.1f}%".format("+" if x > 0 else "", x)


def _ledger_cursor(pid):
    r = db.row("SELECT COALESCE(MAX(id),0) m FROM ledger WHERE profile_id=?", (pid,))
    return r["m"]


def _net_added(pid, after_id):
    """Cash deposited minus withdrawn (PKR) in ledger entries newer than `after_id`."""
    r = db.row("SELECT COALESCE(SUM(amount_p),0) s FROM ledger WHERE profile_id=? AND id>? AND kind IN ('DEPOSIT','WITHDRAWAL')",
               (pid, after_id))
    return pkr(r["s"])


def snapshot():
    """Current numbers and active shares of every profile."""
    out = []
    for p in trading.list_profiles():
        pf = trading.portfolio(p["id"])
        sc = pf["scorecard"]
        hs = sorted(pf["holdings"], key=lambda h: h.get("value", 0), reverse=True)
        out.append({
            "id": p["id"],
            "name": p["name"],
            "start_cash": sc["start_cash"],
            "invested": sc["total_invested"],
            "cash": sc["available_cash"],
            "in_stocks": sc["market_value"],
            "equity": sc["equity"],
            "overall": sc["overall_pl"],
            "overall_pct": sc["overall_pl_pct"],
            "positions": len(hs),
            "holdings": [
                {
                    "symbol": h["symbol"],
                    "shares": h["shares"],
                    "avg_cost": h["avg_cost"],
                    "price": h["price"],
                    "cost": h["cost"],
                    "value": h["value"],
                    "pl": h["pl"],
                    "pl_pct": h["pl_pct"],
                }
                for h in hs
            ],
            "cursor": _ledger_cursor(p["id"]),
        })
    return out


def _save_baseline(snap, now):
    db.set_kv("digest_baseline", {"date": now.strftime("%Y-%m-%d"), "at": iso(now),
                                  "profiles": {str(s["id"]): {"equity": s["equity"], "cursor": s["cursor"]} for s in snap}})


def _baseline(now):
    b = db.get_kv("digest_baseline", None)
    return b if isinstance(b, dict) and b.get("date") == now.strftime("%Y-%m-%d") else None


def _trades_today(pid, now):
    day = now.strftime("%Y-%m-%d")
    rows = db.rows("SELECT symbol, side, realized_p FROM trades WHERE profile_id=? AND substr(ts,1,10)=? ORDER BY id", (pid, day))
    nb = sum(1 for r in rows if r["side"] == "BUY")
    ns = sum(1 for r in rows if r["side"] == "SELL")
    rl = pkr(sum(r["realized_p"] or 0 for r in rows))
    syms = []
    for r in rows:
        if r["symbol"] not in syms:
            syms.append(r["symbol"])
    return nb, ns, rl, syms


def trading_time(s):
    from .util import parse_iso
    return parse_iso(s) if s else None


# ---------- text ----------
_HEADERS = {
    "start": "*PSX day start (1/3)*",
    "mid": "*PSX midday update (2/3)*",
    "end": "*PSX day end (3/3)*",
}


def build(kind, now=None, snap=None):
    """The one message for every profile. kind: 'start' (1/3), 'mid' (2/3), or 'end' (3/3 + summary)."""
    if kind not in KINDS:
        raise ValueError("kind must be start, mid, or end")
    now = now or now_pkt()
    snap = snap if snap is not None else snapshot()
    base = _baseline(now) if kind == "end" else None
    head = _HEADERS[kind] + " - " + now.strftime("%a %d %b %Y, %H:%M")
    lines = [head, ""]
    if not snap:
        lines.append("No profiles yet.")
    tot = {
        "start_cash": 0.0, "invested": 0.0, "cash": 0.0, "stocks": 0.0, "equity": 0.0,
        "day": 0.0, "day_base": 0.0, "overall": 0.0, "buys": 0, "sells": 0, "realized": 0.0,
    }
    have_day = False
    for s in snap:
        lines.append("*%s*" % s["name"])
        lines.append("Capital: PKR %s" % _money(s["start_cash"]))
        lines.append("Invested: PKR %s" % _money(s.get("invested", 0.0)))
        lines.append("In stocks: PKR %s (%d position%s)" % (_money(s["in_stocks"]), s["positions"], "" if s["positions"] == 1 else "s"))
        lines.append("Cash: PKR %s" % _money(s["cash"]))
        lines.append("Total: PKR %s" % _money(s["equity"]))
        hs = s.get("holdings") or []
        if hs:
            lines.append("Shares trading:")
            for h in hs:
                lines.append("• %s: %s sh @ %s -> %s (PKR %s, %s)" % (
                    h["symbol"], _money(h["shares"]), _px(h["avg_cost"]), _px(h["price"]),
                    _money(h["value"]), _pct1(h["pl_pct"]),
                ))
        else:
            lines.append("Shares trading: None (all cash)")
        if kind == "end":
            b = (base or {}).get("profiles", {}).get(str(s["id"]))
            if b:
                day = s["equity"] - b["equity"] - _net_added(s["id"], b["cursor"])
                pct = day / b["equity"] * 100 if b["equity"] else 0.0
                since = ""
                bt = trading_time(base.get("at"))
                if bt and bt > _at(now, times()[0]) + timedelta(minutes=BASELINE_GRACE_MIN):
                    since = " since %s" % bt.strftime("%H:%M")
                lines.append("Today%s: PKR %s (%s)" % (since, _signed(day), _pct(pct)))
                tot["day"] += day
                tot["day_base"] += b["equity"]
                have_day = True
            else:
                lines.append("Today: not available (no start-of-day snapshot)")
            nb, ns, rl, tsyms = _trades_today(s["id"], now)
            tot["buys"] += nb
            tot["sells"] += ns
            tot["realized"] += rl
            sym_note = (" [%s]" % ", ".join(tsyms[:8])) if tsyms else ""
            lines.append("Trades today: %d buy, %d sell%s%s" % (nb, ns, (", realized PKR " + _signed(rl)) if ns else "", sym_note))
            lines.append("Overall: PKR %s (%s)" % (_signed(s["overall"]), _pct(s["overall_pct"])))
        lines.append("")
        tot["start_cash"] += s["start_cash"]
        tot["invested"] += s.get("invested", 0.0)
        tot["cash"] += s["cash"]
        tot["stocks"] += s["in_stocks"]
        tot["equity"] += s["equity"]
        tot["overall"] += s["overall"]
    if len(snap) > 1:
        lines.append("*All profiles*" if kind != "end" else "*All profiles* (Daily Summary)")
        lines.append("Capital: PKR %s" % _money(tot["start_cash"]))
        lines.append("Invested: PKR %s" % _money(tot["invested"]))
        lines.append("In stocks: PKR %s" % _money(tot["stocks"]))
        lines.append("Cash: PKR %s" % _money(tot["cash"]))
        lines.append("Total: PKR %s" % _money(tot["equity"]))
        if kind == "end":
            if have_day:
                day_pct = tot["day"] / tot["day_base"] * 100 if tot["day_base"] else 0.0
                lines.append("Today: PKR %s (%s)" % (_signed(tot["day"]), _pct(day_pct)))
            lines.append("Trades today: %d buy, %d sell%s" % (
                tot["buys"], tot["sells"], (", realized PKR " + _signed(tot["realized"])) if tot["sells"] else ""
            ))
            pct = tot["overall"] / tot["start_cash"] * 100 if tot["start_cash"] else 0.0
            lines.append("Overall: PKR %s (%s)" % (_signed(tot["overall"]), _pct(pct)))
        lines.append("")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def preview(kind):
    """The message as it would go out now. Sends nothing and changes nothing."""
    return build(kind, snap=snapshot())


# ---------- sending ----------
def _refresh():
    try:
        from . import universe
        universe.refresh_quotes()
    except Exception as e:                       # the message still goes out, with the last known prices
        log.warning("digest: quote refresh failed: %s", e)


def send(kind, now=None):
    """Refresh prices, build and send the message. Marks the slot as sent only when WhatsApp accepted it."""
    now = now or now_pkt()
    _refresh()
    snap = snapshot()
    if kind == "start" and not _baseline(now):      # a retry must not move the snapshot to a later time
        _save_baseline(snap, now)
    text = build(kind, now, snap)
    waha.send_text(text)
    db.set_kv("digest_sent_" + kind, now.strftime("%Y-%m-%d"))
    db.log_event(0, "whatsapp", "Sent the day-%s summary for %d profile%s to WhatsApp" % (kind, len(snap), "" if len(snap) == 1 else "s"))
    return text


def _ensure_baseline(now):
    """Keep a start-of-day snapshot even when the start message is switched off or was missed."""
    st = times()[0]
    if not is_trading_day(now) or _baseline(now) or not (_at(now, st) <= now < _at(now, st) + timedelta(minutes=BASELINE_GRACE_MIN)):
        return                                   # a snapshot taken late in the day would make the day's result look too small
    _save_baseline(snapshot(), now)


def maybe_send(now=None):
    """Called every minute by the scheduler."""
    now = now or now_pkt()
    try:
        _ensure_baseline(now)
    except Exception:
        log.exception("digest baseline")
    for kind in KINDS:
        if not due(kind, now):
            continue
        if not waha.configured():
            continue                              # nothing to send to; the WhatsApp settings say what is missing
        last = db.get_kv("digest_try_" + kind)
        if last and last.split("T")[0] == now.strftime("%Y-%m-%d"):
            t = datetime.fromisoformat(last)
            if (now - t).total_seconds() < RETRY_SEC:
                continue
        db.set_kv("digest_try_" + kind, iso(now))
        try:
            send(kind, now)
        except Exception as e:
            log.warning("digest %s failed: %s", kind, e)
            db.log_event(0, "alert", "Day-%s WhatsApp summary was not sent: %s. It will retry in 5 minutes." % (kind, e))


def send_test(kind):
    """'Send now' button: the real message with current numbers, tagged as a test. Does not mark the day as sent."""
    _refresh()
    text = build(kind, snap=snapshot()).replace("\n\n" + DISCLAIMER, "\n\n(Test send)\n" + DISCLAIMER)
    waha.send_text(text)
    return text


def status():
    now = now_pkt()
    st, mi, en = times()
    day = now.strftime("%Y-%m-%d")
    return {
        "trading_day": is_trading_day(now),
        "start_time": "%02d:%02d" % st,
        "mid_time": "%02d:%02d" % mi,
        "end_time": "%02d:%02d" % en,
        "start_sent_today": db.get_kv("digest_sent_start") == day,
        "mid_sent_today": db.get_kv("digest_sent_mid") == day,
        "end_sent_today": db.get_kv("digest_sent_end") == day,
        "scheduled_only": bool(db.get_setting("whatsapp_scheduled_only")),
        "whatsapp_ready": waha.configured(),
    }
