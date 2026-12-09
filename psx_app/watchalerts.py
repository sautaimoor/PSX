"""Watchlist alerts: tell me when a stock I bookmarked ("Watch" on Trade > Opportunities) becomes worth a look.

Two things fire an alert, each once per change:
  * its verdict rises to BUY or STRONG BUY (from NEUTRAL, SELL, STRONG SELL, nothing, or from BUY to STRONG BUY);
  * it reaches its entry zone: a complete Short / Medium / Long-Term set-up while the verdict is BUY or STRONG BUY.
The first look at a newly watched stock only records where it stands (no alert for a state that already existed). When a stock falls back
(for example from BUY to NEUTRAL) the memory falls back with it, so the next rise alerts again.

An alert is a `watchalert` event: it appears on the Timeline, in the mobile notification feed (so Firebase push reaches the phone), and, when
the profile has WhatsApp switched on and WAHA is configured, as a WhatsApp message. Nothing is bought or sold from here.
"""
import logging
import threading
from . import db, horizon, signals, trading, waha
from .util import iso

log = logging.getLogger("psx.watchalerts")
RANK = {"STRONG SELL": 0, "SELL": 1, "NEUTRAL": 2, "BUY": 3, "STRONG BUY": 4}
_lock = threading.Lock()


def _rank(v):
    return RANK.get(v, -1)


def _state():
    st = db.get_kv("watch_alert_state", None)
    return st if isinstance(st, dict) else {}


def _message(sym, prev, now, hz, up, entry):
    bits = []
    if up:
        bits.append(f"{sym} upgraded to {now['v']}" + (f" (was {prev['v']})" if prev.get("v") else " (no verdict before)"))
    if entry:
        label = (hz or {}).get("base_label") or (hz or {}).get("label") or "entry"
        plan = (hz or {}).get("plan") or {}
        bits.append((f"{sym} reached its entry zone" if not up else "it is also in its entry zone") + f": {label} set-up"
                     + (f", entry PKR {plan['entry']:,.2f}, target PKR {plan['target']:,.2f} ({plan['target_pct']:+g}%), stop PKR {plan['stop']:,.2f} ({-abs(plan['stop_pct']):g}%)" if plan.get("entry") else ""))
    return "Watchlist alert: " + "; ".join(bits)


def check(now=None):
    """Look at every watched stock once. Returns the number of alerts sent. Safe to call every minute."""
    if not _lock.acquire(blocking=False):
        return 0
    fired = 0
    try:
        watched = db.rows("SELECT profile_id, symbol FROM watchlist ORDER BY profile_id, symbol")
        st, keep, changed = _state(), set(), False
        profiles = {}
        for w in watched:
            pid, sym = w["profile_id"], w["symbol"]
            key = f"{pid}:{sym}"
            keep.add(key)
            v = (signals.best(sym) or {}).get("verdict")
            try:
                hz = horizon.cached(sym)
            except Exception:
                hz = None
            entry_now = bool(hz and hz.get("fit") == "full" and hz.get("active"))
            cur = {"v": v, "entry": entry_now}
            prev = st.get(key)
            if prev is None:                                          # first look: remember, never alert
                st[key], changed = dict(cur, at=iso()), True
                continue
            up = v in horizon.BUY_VERDICTS and _rank(v) > _rank(prev.get("v"))
            entry = entry_now and not prev.get("entry")
            if cur["v"] != prev.get("v") or cur["entry"] != prev.get("entry"):
                st[key], changed = dict(cur, at=iso()), True
            if not (up or entry):
                continue
            msg = _message(sym, prev, cur, hz, up, entry)
            plan = (hz or {}).get("plan") or {}
            db.log_event(pid, "watchalert", msg, {"symbol": sym, "verdict": v, "was": prev.get("v"), "upgrade": up, "entry_zone": entry,
                                                  "horizon": (hz or {}).get("horizon"), "entry": plan.get("entry"), "target": plan.get("target"), "stop": plan.get("stop")})
            fired += 1
            try:
                p = profiles.get(pid) or profiles.setdefault(pid, trading.get_profile(pid))
                if p["whatsapp_on"] and waha.configured() and not db.get_setting("whatsapp_scheduled_only"):
                    waha.send_text(msg + "\n_Simulated money. Not investment advice._")
            except Exception as e:                                    # WhatsApp trouble must not stop the other alerts
                log.warning("watch alert whatsapp %s: %s", sym, e)
        for key in [k for k in st if k not in keep]:                  # stocks no longer watched
            st.pop(key)
            changed = True
        if changed:
            db.set_kv("watch_alert_state", st)
    finally:
        _lock.release()
    return fired
