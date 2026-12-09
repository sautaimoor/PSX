"""Autopilot cycle: guardrails first, then technical exits, then technical entries.

Precedence: guardrails (max profit / max loss)  >  autopilot signals  >  manual orders.
Manual buys are locked from autopilot *signal* sells unless the profile opts in
(`manage_manual`); guardrails always apply because they are risk limits.
"""
import logging
import threading
from datetime import timedelta
from . import charges, db, horizon, pipeline, trading, signals, universe, market, waha, investing, xmlstore, config, scanner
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


# --- "keep while still STRONG BUY": remember the highest profit % a held position reached after passing max profit ---
def _pk(pid, sym):
    return f"hold_peak:{pid}:{sym}"


def _peak(pid, sym, opened):
    v = db.get_kv(_pk(pid, sym))
    return v["peak"] if isinstance(v, dict) and v.get("opened") == opened else None


def _set_peak(pid, sym, opened, peak):
    db.set_kv(_pk(pid, sym), {"peak": round(peak, 4), "opened": opened})


def _clear_peak(pid, sym):
    with db.tx() as c:
        c.execute("DELETE FROM kv WHERE key=?", (_pk(pid, sym),))


def _drop_stale_peaks(pid, held):
    prefix = f"hold_peak:{pid}:"
    with db.tx() as c:
        for r in c.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall():
            if r["key"][len(prefix):] not in held:
                c.execute("DELETE FROM kv WHERE key=?", (r["key"],))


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
    cfg = scanner.get_cfg(pid)
    auto_sell = cfg["auto_sell"]
    actions, notes, kids, trade_ids = [], [], [], []
    kids.append({"t": f"Mode: auto-buy {'ON' if cfg['on'] else 'OFF'}, auto-sell {'ON' if auto_sell else 'OFF'}"
                      + (", managing manual positions too" if p["manage_manual"] else "") + (" (run by you)" if force else ""), "k": "info"})
    universe.ensure_quotes(240 if not force else 60)

    def sold(h, why, source):
        t = trading.place_order(pid, h["symbol"], "SELL", h["shares"], source, why)
        trade_ids.append(t["id"])
        actions.append(f"SOLD {t['shares']} {t['symbol']} @ {t['price']:,.2f} - {why}")
        kids.append({"t": f"Sold {t['symbol']}: {why}", "k": "sell"})

    # 1) guardrails on every holding (max profit / max loss)
    pf = trading.portfolio(pid)
    keep, trail = bool(p["keep_if_strong"]), p["trail_pct"]
    opened = {r["symbol"]: r["opened"] for r in db.rows("SELECT symbol, opened FROM holdings WHERE profile_id=?", (pid,))}
    _drop_stale_peaks(pid, opened)
    pipeline.drop_stale_pos_meta(pid, opened)
    planned = {r["symbol"] for r in db.rows("SELECT symbol FROM holdings WHERE profile_id=? AND horizon IS NOT NULL", (pid,))}
    for h in pf["holdings"]:
        sym, why = h["symbol"], None
        peak = _peak(pid, sym, opened.get(sym))
        if sym in planned and h["pl_pct"] > -p["max_loss_pct"]:
            pass                                    # its horizon plan (target, stop, trailing stop) decides when it is sold; only the max loss limit still applies
        elif h["pl_pct"] >= p["max_profit_pct"]:
            why = f"Max profit {p['max_profit_pct']:g}% reached ({h['pl_pct']:+.2f}%)"
            if keep:
                sig = signals.get_signal(sym)
                strong = sig.get("verdict") == "STRONG BUY" and signals.may_trigger_buy(sig)
                src_name = "Investing.com" if sig.get("source") == "investing" else "technical signal"
                strict_inv = signals.signal_source_mode() == "investing"
                if strong and peak is not None and h["pl_pct"] <= peak - trail:
                    why = f"Gain protection: profit fell to {h['pl_pct']:+.2f}% from its high of {peak:+.2f}% (limit {trail:g} points)"
                elif strong:
                    peak = max(peak if peak is not None else h["pl_pct"], h["pl_pct"])
                    _set_peak(pid, sym, opened.get(sym), peak)
                    kids.append({"t": f"{sym}: {why}, but {src_name} still says STRONG BUY, so it is kept. "
                                      f"It will be sold when the verdict weakens or profit falls to {peak - trail:+.2f}% (high {peak:+.2f}% minus {trail:g})",
                                 "k": "ok"})
                    continue
                else:
                    now_v = sig.get("verdict") or "no verdict"
                    if strict_inv:
                        why += (f" and Investing.com no longer says STRONG BUY ({now_v})" if sig.get("verdict") and sig.get("source") in signals.INVESTING_SOURCES
                                else " and there is no fresh Investing.com STRONG BUY")
                    else:
                        why += (f" and the signal no longer says STRONG BUY ({now_v})" if sig.get("verdict")
                                else " and there is no fresh STRONG BUY")
        elif keep and peak is not None and h["pl_pct"] <= peak - trail and h["pl_pct"] > -p["max_loss_pct"]:
            why = f"Gain protection: profit fell to {h['pl_pct']:+.2f}% from its high of {peak:+.2f}% (limit {trail:g} points)"
        elif h["pl_pct"] <= -p["max_loss_pct"]:
            why = f"Max loss {p['max_loss_pct']:g}% reached ({h['pl_pct']:+.2f}%)"
        if not why:
            continue
        if not auto_sell:
            actions.append(f"ALERT {h['symbol']}: {why} - auto-sell is OFF, not sold")
            kids.append({"t": f"{h['symbol']}: {why}. Auto-sell is OFF so nothing was sold - your decision", "k": "warn"})
            continue
        try:
            sold(h, why, "GUARDRAIL")
            _clear_peak(pid, sym)
        except trading.OrderError as e:
            notes.append(f"{h['symbol']}: guardrail sell blocked ({e})")
            kids.append({"t": f"{h['symbol']}: guardrail sell blocked ({e})", "k": "warn"})

    # 1b) horizon exits: Two-Stage Asymmetric Exit (Stage 1 locks 50% at target + breakeven stop; Stage 2 trails remainder)
    try:
        horizon.track_peaks()
        if pipeline.exits(pid, p, auto_sell, sold, lambda t, k: kids.append({"t": t, "k": k}), cfg=cfg):
            pass
    except Exception as e:
        log.exception("horizon exits")
        notes.append(f"horizon exits failed: {e}")
        kids.append({"t": f"Horizon exits failed: {e}", "k": "warn"})

    # 1c) pyramiding add-ons: scale into winners (+2.5% gain with intact BUY/STRONG BUY -> add 50% tranche, stop -> breakeven)
    try:
        pyr = pipeline.pyramid_addons(pid, p, cfg, lambda t, k: kids.append({"t": t, "k": k}))
        if pyr and pyr.get("trade_ids"):
            trade_ids += pyr["trade_ids"]
            actions += pyr["actions"]
    except Exception as e:
        log.exception("pyramid addons")
        notes.append(f"pyramid add-ons failed: {e}")
        kids.append({"t": f"Pyramid add-ons failed: {e}", "k": "warn"})

    # 2) technical exits (STRONG SELL) + a status line for every holding
    pf = trading.portfolio(pid)
    for h in pf["holdings"]:
        sig = signals.get_signal(h["symbol"])
        if sig.get("note"):
            notes.append(f"{h['symbol']}: {sig['note']}")
        verdict = sig.get("verdict")
        label = f"{h['symbol']}: {verdict or 'no verdict'} ({sig.get('source')}), P/L {h['pl_pct']:+.1f}%"
        if verdict == "STRONG SELL" and sig.get("reliable", 1):
            if h["manual_lock"] and not p["manage_manual"]:
                notes.append(f"{h['symbol']}: STRONG SELL ignored (manual position, autopilot not allowed to sell it)")
                kids.append({"t": f"{label} - STRONG SELL ignored: it is a position you bought by hand", "k": "skip"})
                continue
            if not auto_sell:
                actions.append(f"ALERT {h['symbol']}: STRONG SELL - auto-sell is OFF, not sold")
                kids.append({"t": f"{label} - STRONG SELL, but auto-sell is OFF so it was kept", "k": "warn"})
                continue
            try:
                sold(h, f"STRONG SELL ({sig.get('source')})", "AUTOPILOT")
            except trading.OrderError as e:
                notes.append(f"{h['symbol']}: exit blocked ({e})")
                kids.append({"t": f"{label} - exit blocked ({e})", "k": "warn"})
        else:
            kids.append({"t": f"{label} - kept", "k": "ok"})

    # 3) technical entries from the watchlist (STRONG BUY from Investing.com only)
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
            kids.append({"t": f"Watching {sym}: {sig.get('verdict') or 'no verdict'} - no entry", "k": "skip"})
            continue
        if not signals.may_trigger_buy(sig):
            msg = (f"STRONG BUY ignored - needs a fresh Investing.com verdict (have {sig.get('source')})"
                   if signals.signal_source_mode() == "investing"
                   else f"STRONG BUY ignored - signal not fresh or not enough history (have {sig.get('source')})")
            notes.append(f"{sym}: {msg}")
            kids.append({"t": f"Watching {sym}: {msg}", "k": "skip"})
            continue
        cash_p = trading.get_profile(pid)["cash_p"]
        budget_p = min(int(equity * 100 * p["max_alloc_pct"] / 100.0), cash_p)
        fee_mult = 1 + charges.all_in_rate()
        shares = charges.fit_shares(int(budget_p / (comp["price_p"] * fee_mult)), comp["price_p"], cash_p)
        if shares < 1:
            notes.append(f"{sym}: not enough cash for 1 share within the allocation limit")
            kids.append({"t": f"{sym}: not enough cash for 1 share within the allocation limit", "k": "warn"})
            continue
        try:
            t, _pl = pipeline.buy(pid, sym, comp, shares, "AUTOPILOT", f"STRONG BUY ({sig.get('source')})", cfg)
            trade_ids.append(t["id"])
            actions.append(f"BOUGHT {t['shares']} {t['symbol']} @ {t['price']:,.2f} - STRONG BUY")
            kids.append({"t": f"Bought {t['symbol']} from your watchlist: STRONG BUY", "k": "buy"})
            buys += 1
        except trading.OrderError as e:
            notes.append(f"{sym}: entry blocked ({e})")
            kids.append({"t": f"{sym}: entry blocked ({e})", "k": "warn"})

    # 3b) auto-buy scanner: ranks every stock and buys within the user's spending limit
    scan_res = None
    try:
        scan_res = scanner.maybe_scan(pid)
        if scan_res:
            trade_ids += scan_res.get("trade_ids", [])
            actions += [f"BOUGHT {b['shares']} {b['symbol']} @ {b['price']:,.2f} - AUTO-BUY score {b['score']:g}" for b in scan_res["bought"]]
            notes += scan_res["notes"][:3]
            kids += [{"t": c["t"], "k": c["k"]} for c in scanner.scan_detail(scan_res)["children"]]
    except Exception as e:
        log.exception("scanner failed")
        notes.append(f"auto-buy scan failed: {e}")
        kids.append({"t": f"Auto-buy scan failed: {e}", "k": "warn"})

    # 3c) Asad: invests with his own budget at the same time as the scanner
    try:
        from . import asad
        asad_res = asad.run(pid, force)
        if asad_res:
            trade_ids += asad_res["trade_ids"]
            actions += asad.actions(asad_res)
            notes += asad_res["notes"][:2]
            kids += [{"t": c["t"], "k": c["k"]} for c in asad.detail(asad_res)["children"][:8]]
    except Exception as e:
        log.exception("asad failed")
        notes.append(f"Asad failed: {e}")
        kids.append({"t": f"Asad failed: {e}", "k": "warn"})

    # 4) housekeeping
    after = trading.portfolio(pid)
    _refresh_news([h["symbol"] for h in after["holdings"]])
    now = now_pkt()
    with db.tx() as c:
        c.execute("UPDATE profiles SET last_run=?, next_run=? WHERE id=?",
                  (iso(now), iso(now + timedelta(minutes=p["interval_min"])), pid))
    summary = {"actions": actions, "notes": notes[:10]}
    n_trades = len(trade_ids)
    title = (f"Autopilot cycle: {n_trades} trade{'s' if n_trades != 1 else ''}" if n_trades else "Autopilot cycle: no trades")
    if any(a.startswith("ALERT") for a in actions):
        title += " - needs your attention"
    db.log_event(pid, "autopilot", title, {"children": kids[:30], "trade_ids": trade_ids, "forced": bool(force)})
    if notify and p["whatsapp_on"] and waha.configured() and not db.get_setting("whatsapp_scheduled_only"):
        try:
            waha.notify(pid, "cycle", actions)
            summary["whatsapp"] = "sent"
            db.log_event(pid, "whatsapp", "WhatsApp update sent", {"children": [{"t": a, "k": "info"} for a in actions[:6]]})
        except Exception as e:
            summary["whatsapp"] = f"failed: {e}"
            db.log_event(pid, "alert", f"WhatsApp send failed: {e}")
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
        if p["paused"] or not p["whatsapp_on"] or db.get_setting("whatsapp_scheduled_only"):
            continue
        ref = parse_iso(p["last_review"] or p["created"])
        if ref and now - ref >= timedelta(days=days):
            out.append(p["id"])
    return out


def run_review(pid):
    waha.notify(pid, "review")
    with db.tx() as c:
        c.execute("UPDATE profiles SET last_review=? WHERE id=?", (iso(), pid))
