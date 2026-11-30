"""Autopilot cycle: guardrails first, then technical exits, then technical entries.

Precedence: guardrails (max profit / max loss)  >  autopilot signals  >  manual orders.
Manual buys are locked from autopilot *signal* sells unless the profile opts in
(`manage_manual`); guardrails always apply because they are risk limits.
"""
import logging
import threading
from datetime import timedelta
from . import db, trading, signals, universe, market, waha, investing, xmlstore, config, scanner
from .util import iso, now_pkt, age_minutes, parse_iso

log = logging.getLogger("psx.autopilot")
MAX_NEW_BUYS_PER_CYCLE = 3


def _bought_today(pid, symbol):
    r = db.row("SELECT 1 FROM trades WHERE profile_id=? AND symbol=? AND side='BUY' AND source='AUTOPILOT' AND ts>=?",
               (pid, symbol, now_pkt().date().isoformat()))
    return bool(r)


def _refresh_news(symbols):
    """Fetch headlines once a day for held stocks (cached in XML, shown in WhatsApp + portfolio)."""
    for s in symbols:
        _, fetched = xmlstore.load_news(s)
        if fetched and (age_minutes(fetched) or 1e9) < 24 * 60:
            continue
        try:
            investing.news_for(s)
        except investing.Blocked:
            return
        except Exception as e:
            log.info("news %s: %s", s, e)


_pid_locks = {}
_pid_locks_guard = threading.Lock()


def run_cycle(pid, force=False, notify=True):
    """One autopilot pass for a profile. A profile never runs two cycles at once (scheduled + 'Run now')."""
    with _pid_locks_guard:
        lock = _pid_locks.setdefault(pid, threading.Lock())
    if not lock.acquire(blocking=False):
        return {"skipped": "a cycle for this profile is already running"}
    try:
        return _run_cycle(pid, force, notify)
    finally:
        lock.release()


def _run_cycle(pid, force=False, notify=True):
    p = trading.get_profile(pid)
    if p["paused"]:
        return {"skipped": "profile is paused"}
    if not force:
        if not p["autopilot_on"]:
            return {"skipped": "autopilot is off"}
        if p["market_hours_only"] and not market.is_open():
            return {"skipped": "market closed"}
    actions, notes = [], []
    universe.ensure_quotes(240 if not force else 60)

    # 1) guardrails on every holding
    pf = trading.portfolio(pid)
    for h in pf["holdings"]:
        why = None
        if h["pl_pct"] >= p["max_profit_pct"]:
            why = f"Max profit {p['max_profit_pct']:g}% reached ({h['pl_pct']:+.2f}%)"
        elif h["pl_pct"] <= -p["max_loss_pct"]:
            why = f"Max loss {p['max_loss_pct']:g}% reached ({h['pl_pct']:+.2f}%)"
        if why:
            try:
                t = trading.place_order(pid, h["symbol"], "SELL", h["shares"], "GUARDRAIL", why)
                actions.append(f"SOLD {t['shares']} {t['symbol']} @ {t['price']:,.2f} - {why}")
            except trading.OrderError as e:
                notes.append(f"{h['symbol']}: guardrail sell blocked ({e})")

    # 2) technical exits (STRONG SELL)
    pf = trading.portfolio(pid)
    held = [h["symbol"] for h in pf["holdings"]]
    for h in pf["holdings"]:
        sig = signals.get_signal(h["symbol"])
        if sig.get("note"):
            notes.append(f"{h['symbol']}: {sig['note']}")
        if sig.get("verdict") == "STRONG SELL" and sig.get("reliable", 1):
            if h["manual_lock"] and not p["manage_manual"]:
                notes.append(f"{h['symbol']}: STRONG SELL ignored (manual position, autopilot not allowed to sell it)")
                continue
            try:
                t = trading.place_order(pid, h["symbol"], "SELL", h["shares"], "AUTOPILOT",
                                        f"STRONG SELL ({sig.get('source')})")
                actions.append(f"SOLD {t['shares']} {t['symbol']} @ {t['price']:,.2f} - STRONG SELL")
            except trading.OrderError as e:
                notes.append(f"{h['symbol']}: exit blocked ({e})")

    # 3) technical entries (STRONG BUY from Investing.com only)
    pf = trading.portfolio(pid)
    equity = pf["scorecard"]["equity"]
    held = {h["symbol"] for h in pf["holdings"]}
    buys = 0
    for sym in trading.watchlist(pid):
        if buys >= MAX_NEW_BUYS_PER_CYCLE:
            break
        if sym in held or trading.in_cooldown(pid, sym) or _bought_today(pid, sym):
            continue
        comp = db.row("SELECT * FROM companies WHERE symbol=?", (sym,))
        if not comp or not comp["price_p"]:
            continue
        if p["shariah_only"] and comp["shariah"] != "Islamic":
            continue
        sig = signals.get_signal(sym)
        if sig.get("verdict") != "STRONG BUY":
            continue
        if not signals.may_trigger_buy(sig):
            notes.append(f"{sym}: STRONG BUY ignored - needs a fresh Investing.com verdict (have {sig.get('source')})")
            continue
        cash_p = trading.get_profile(pid)["cash_p"]
        budget_p = min(int(equity * 100 * p["max_alloc_pct"] / 100.0), cash_p)
        fee_mult = 1 + db.get_setting("fee_bps") / 10000.0
        shares = int(budget_p / (comp["price_p"] * fee_mult))
        if shares < 1:
            notes.append(f"{sym}: not enough cash for 1 share within the allocation limit")
            continue
        try:
            t = trading.place_order(pid, sym, "BUY", shares, "AUTOPILOT", f"STRONG BUY ({sig.get('source')})")
            actions.append(f"BOUGHT {t['shares']} {t['symbol']} @ {t['price']:,.2f} - STRONG BUY")
            buys += 1
        except trading.OrderError as e:
            notes.append(f"{sym}: entry blocked ({e})")

    # 3b) auto-buy scanner: ranks every stock and buys within the user's spending limit
    try:
        a, n = scanner.maybe_scan(pid)
        actions += a
        notes += n
    except Exception as e:
        log.exception("scanner failed")
        notes.append(f"auto-buy scan failed: {e}")

    # 4) housekeeping
    after = trading.portfolio(pid)
    _refresh_news([h["symbol"] for h in after["holdings"]])
    now = now_pkt()
    with db.tx() as c:
        c.execute("UPDATE profiles SET last_run=?, next_run=? WHERE id=?",
                  (iso(now), iso(now + timedelta(minutes=p["interval_min"])), pid))
    summary = {"actions": actions, "notes": notes[:10]}
    db.log_event(pid, "autopilot", "; ".join(actions) if actions else "Cycle ran, no trades" + (f" ({'; '.join(notes[:3])})" if notes else ""))
    if notify and p["whatsapp_on"] and waha.configured():
        try:
            waha.notify(pid, "cycle", actions)
            summary["whatsapp"] = "sent"
        except Exception as e:
            summary["whatsapp"] = f"failed: {e}"
            db.log_event(pid, "whatsapp", f"Send failed: {e}")
    return summary


def due_profiles():
    now = now_pkt()
    out = []
    for p in trading.list_profiles():
        if p["paused"] or not p["autopilot_on"]:
            continue
        nr = parse_iso(p["next_run"]) if p["next_run"] else None
        if nr is None or nr <= now:
            if p["market_hours_only"] and not market.is_open():
                continue
            out.append(p["id"])
    return out


def due_reviews():
    days = db.get_setting("review_days")
    now = now_pkt()
    out = []
    for p in trading.list_profiles():
        if p["paused"] or not p["whatsapp_on"]:
            continue
        ref = parse_iso(p["last_review"] or p["created"])
        if ref and now - ref >= timedelta(days=days):
            out.append(p["id"])
    return out


def run_review(pid):
    waha.notify(pid, "review")
    with db.tx() as c:
        c.execute("UPDATE profiles SET last_review=? WHERE id=?", (iso(), pid))
