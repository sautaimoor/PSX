"""Data-problem registry and the alert list shown in the alert box.

Code that fetches data calls `ok(source)` or `fail(source, message)`; a failure streak is stored in the database, so it
survives a restart and shows how long a problem has lasted. `alerts(pid)` combines those records with checks made on the
spot (stale prices, holdings without a price or an Investing.com page, a failed scan...) into one list. Every alert says
what happened, what it affects and what to do, in plain words.
"""
import logging
from . import db, config, market
from .util import iso, now_pkt, parse_iso, age_minutes

log = logging.getLogger("psx.health")
EXPIRE_HOURS = 24          # a recorded failure that nothing has retried for this long is no longer shown

# What each recorded source means to the user.
SOURCES = {
    "psx_quotes": ("error", "Live prices from PSX could not be read",
                   "Prices, profit and loss and the guardrails use old numbers until this works again.",
                   "Nothing to do if it is only a short outage: the app retries every minute. If it lasts, check the PC's internet connection."),
    "psx_discovery": ("error", "The daily market refresh from PSX failed",
                      "New companies, price history, risk ratings and signals are not being updated.",
                      "The app retries by itself. Press Retry now, or check the PC's internet connection."),
    "psx_history": ("warn", "Some PSX daily price files could not be downloaded",
                    "Risk ratings and computed signals may be based on a shorter history than usual.",
                    "The app retries at the next daily refresh. No action needed unless it lasts for days."),
    "psx_backfill": ("warn", "The PSX history backfill could not fetch most stocks",
                     "Score Lab and Asad keep saying there is not enough history until the stocks have 120 stored days (the 200-day average needs 200).",
                     "Check the PC's internet connection and that dps.psx.com.pk opens. Settings > Data & Alerts > History backfill has a Retry button."),
    "investing": ("error", "Investing.com cannot be reached",
                  "Auto-buy is paused (a buy needs a fresh Investing.com STRONG BUY). Sells still work with PSX-computed signals.",
                  "Check the PC's internet connection. The app retries on every cycle."),
    "waha": ("warn", "WhatsApp (WAHA) did not accept a message",
             "You may miss WhatsApp updates. Trading is not affected.",
             "Open Autopilot Settings, then Notifications, and press Test all switched-on. Check that the WAHA program is running and its session is connected."),
}


def _rec(source):
    return db.get_kv("health:" + source) or {}


def ok(source):
    """A fetch worked. Only writes when it clears a failure or the last success is old, so busy code paths stay cheap."""
    r = _rec(source)
    if r.get("count") or (age_minutes(r.get("ok_at")) or 1e9) > 5:
        db.set_kv("health:" + source, {"ok_at": iso(), "fail_at": r.get("fail_at"), "count": 0, "since": None, "msg": ""})


def fail(source, message):
    r = _rec(source)
    n = int(r.get("count") or 0)
    db.set_kv("health:" + source, {"ok_at": r.get("ok_at"), "fail_at": iso(), "count": n + 1,
                                   "since": r.get("since") if n else iso(), "msg": str(message)[:300]})
    log.warning("data problem (%s): %s", source, message)


def _alert(aid, level, title, detail, impact, action, since=None, tab=None):
    return {"id": aid, "level": level, "title": title, "detail": detail, "impact": impact, "action": action,
            "since": since, "tab": tab}


def _hhmm(s):
    return (s or "")[11:16] or "unknown"


def _show_investing_alerts():
    return bool(db.get_setting("show_investing_warnings"))


def _recorded():
    out = []
    show_inv = _show_investing_alerts()
    for src, (level, title, impact, action) in SOURCES.items():
        if src == "investing" and not show_inv:
            continue
        r = _rec(src)
        if not r.get("count"):
            continue
        age = age_minutes(r.get("fail_at"))
        if age is not None and age > EXPIRE_HOURS * 60:
            continue
        n = r["count"]
        detail = f"{r.get('msg') or 'No details'}  (failed {n} time{'s' if n != 1 else ''} in a row, last at {_hhmm(r.get('fail_at'))})"
        out.append(_alert("rec:" + src, level, title, detail, impact, action, r.get("since")))
    return out


def _market_checks(recorded_ids):
    out = []
    demo = config.demo_mode()
    if demo:
        return out
    show_inv = _show_investing_alerts()
    # Investing.com limiting requests (only shown if enabled in Settings)
    from . import investing
    if show_inv and investing.is_blocked():
        until = investing.blocked_until()
        out.append(_alert("investing_blocked", "warn", "Investing.com is limiting requests",
                          f"{db.get_kv('investing_block_reason', '') or 'Rate limit'}. Requests are paused until {_hhmm(iso(until))}.",
                          "Auto-buy is paused, because a buy needs a fresh Investing.com STRONG BUY. Selling still works with signals computed from PSX prices.",
                          "Nothing to do: the app resumes by itself. If this keeps coming back, tell me and I will slow the requests down."))
    # stale prices (only worth a separate alert when no recorded failure already explains it)
    if "rec:psx_quotes" not in recorded_ids and market.is_open():
        age = age_minutes(db.get_kv("last_quotes_at", None))
        limit = max(15.0, 3 * db.get_setting("quote_refresh_sec") / 60.0)
        if age is None or age > limit:
            when = f"last updated at {_hhmm(db.get_kv('last_quotes_at'))}" if age is not None else "never updated"
            out.append(_alert("quotes_stale", "warn", "Prices look out of date",
                              f"The market is open but prices were {when}.",
                              "Profit, loss and the guardrails may use old prices.",
                              "Press Retry now. If it does not clear, check the PC's internet connection."))
    # discovery
    st = db.get_kv("universe_status", {}) or {}
    if st.get("ok") is False and not st.get("running") and "rec:psx_discovery" not in recorded_ids:
        out.append(_alert("universe_failed", "error", "The market refresh did not finish", st.get("message", ""),
                          "Companies, history and ratings are not being updated.", "Press Retry now."))
    elif st.get("ok") and st.get("count") and st.get("history_failures", 0) / max(1, st["count"]) > 0.25:
        n, c = st["history_failures"], st["count"]
        out.append(_alert("history_short", "warn", f"{n} of {c} companies have under 30 days of price history",
                          "PSX daily files for these companies could not be loaded, or the companies are new.",
                          "Their risk rating and computed signals are limited. Stocks with too little history show as Not rated.",
                          "No action needed unless it lasts for days: the history fills in at the next daily refresh."))
    # the index strip at the top of Opportunities (only warn when Investing.com warnings are enabled)
    if show_inv:
        bad = [lbl for lbl, _c, _s in config.MACRO_INDICES
               if not (db.get_kv("macro:" + lbl) or {}).get("last") and db.get_kv("macro_err:" + lbl)]
        if bad:
            out.append(_alert("macro", "warn", "Market indices could not be read", ", ".join(bad),
                              "The index strip on Opportunities is empty for these. Trading is not affected.",
                              "Usually caused by the Investing.com limit above; it clears by itself."))
    return out


def _profile_checks(pid):
    out = []
    demo = config.demo_mode()
    rows = db.rows("SELECT h.symbol, c.price_p, c.name FROM holdings h LEFT JOIN companies c ON c.symbol=h.symbol "
                   "WHERE h.profile_id=? ORDER BY h.symbol", (pid,))
    from . import investing
    nop = [r["symbol"] for r in rows if not r["price_p"]]
    if nop:
        out.append(_alert("holding_price", "error", f"No live price for {', '.join(nop)}",
                          "These stocks are in your portfolio but the app has no current price for them.",
                          "Their value, profit and loss and the guardrails (max profit, max loss) cannot be worked out correctly.",
                          "Press Retry now. If it stays, the symbol may have been renamed or delisted: check it on the PSX website.",
                          tab="port"))
    if not demo and _show_investing_alerts():
        nomap = [r["symbol"] for r in rows if r["symbol"] not in nop and investing.no_page_known(r["symbol"])]
        if nomap:
            out.append(_alert("holding_mapping", "warn", f"No Investing.com page for {', '.join(nomap)}",
                              "The app could not match these holdings to a page on Investing.com.",
                              "Their STRONG SELL signal comes from PSX-computed indicators only. Auto-buy cannot pick them.",
                              "Open the URL Manager, find the stock and paste its Investing.com address.",
                              tab="url"))
    last = db.get_kv(f"scan_last:{pid}") or {}
    if any(str(n).startswith("Scan failed") for n in (last.get("notes") or [])) and (age_minutes(last.get("ts")) or 1e9) < 24 * 60:
        why = next(str(n) for n in last["notes"] if str(n).startswith("Scan failed"))
        out.append(_alert("scan_failed", "error", "The last auto-buy scan failed", why,
                          "No stocks were bought in that scan.", "The next scan retries by itself. Press Scan & buy now in Auto-buy to try again.",
                          last.get("ts"), tab="auto:buy"))
    ap = _rec(f"autopilot:{pid}")
    if ap.get("count") and (age_minutes(ap.get("fail_at")) or 1e9) < EXPIRE_HOURS * 60:
        out.append(_alert("autopilot_failed", "error", "The autopilot cycle failed", ap.get("msg", ""),
                          "Auto-sell and the guardrails did not run in that cycle.", "The next cycle retries by itself. Check the Timeline for details.",
                          ap.get("since"), tab="time"))
    # agent watch
    try:
        from .agents import watch
        for a in watch.alerts(pid):
            out.append(a)
    except Exception:       # the optional agents must never break the alert list
        log.exception("agent alerts")
    return out


def alerts(pid=None):
    rec = _recorded()
    out = rec + _market_checks({a["id"] for a in rec})
    if pid:
        out += _profile_checks(int(pid))
    out.sort(key=lambda a: (a["level"] != "error", a["id"]))
    return out
