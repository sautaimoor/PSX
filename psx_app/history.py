"""Price history from PSX's official daily "Market Summary (Closing)" downloads.

One small ZIP per trading day (all symbols) -> per-symbol XML history in data/history.
PSX's own LDCP (previous close, adjusted on ex-dates) is compared with our stored previous close:
a difference means a bonus/split/dividend, and earlier bars are rescaled so indicators don't see fake crashes.
"""
import logging
import threading
import time
from datetime import timedelta
from . import config, db, psx_source, xmlstore, demo
from .util import iso, now_pkt

log = logging.getLogger("psx.history")
ADJ_TOLERANCE = 0.003      # |LDCP / previous close - 1| above this => corporate action, rescale history


def _candidate_dates(days):
    today = now_pkt().date()
    d, out = today - timedelta(days=days), []
    while d <= today:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _load_done():
    pairs, _ = xmlstore.load_pairs("summary_done")
    return dict(pairs)


def merge_day(bars, row):
    """Merge one official day row into a symbol's bar list (in place). Returns (added, adjusted)."""
    ds = row["d"]
    existing = [b for b in bars if b["d"] == ds]
    if existing and not existing[0]["provisional"]:
        return 0, 0
    adjusted = 0
    prev = [b for b in bars if b["d"] < ds and not b["provisional"]]
    if prev and row.get("ldcp") and prev[-1]["c"] > 0:
        f = row["ldcp"] / prev[-1]["c"]
        if abs(f - 1) > ADJ_TOLERANCE:
            for b in bars:
                if b["d"] < ds:
                    b["c"] = round(b["c"] * f, 4)
                    for k in ("o", "h", "l"):
                        if b.get(k) is not None:
                            b[k] = round(b[k] * f, 4)
            adjusted = 1
    bars[:] = [b for b in bars if b["d"] != ds]
    nb = {"d": ds, "c": row["close"], "v": row["volume"], "provisional": False}
    for src_k, dst_k in (("open", "o"), ("high", "h"), ("low", "l")):
        val = row.get(src_k)
        if val is not None and val > 0:
            nb[dst_k] = val
    bars.append(nb)
    bars.sort(key=lambda b: b["d"])
    return 1, adjusted


def sync(symbols, progress=None, days=None, force=False):
    """Download missing daily summaries and merge them into the XML history of `symbols`."""
    symbols = set(symbols)
    stats = {"days_fetched": 0, "days_none": 0, "bars_added": 0, "adjusted": 0, "errors": []}
    if config.demo_mode():
        for s in symbols:
            xmlstore.save_history(s, demo.eod(s), "demo", eod_fetched=True)
        stats["bars_added"] = len(symbols)
        return stats
    days = days or db.get_setting("history_days")
    today = now_pkt().date().isoformat()
    done = {} if force else _load_done()
    dates = _candidate_dates(days)
    todo = [d for d in dates if d == today or done.get(d) not in ("ok", "none")]
    fetched, consecutive_err = {}, 0
    for i, ds in enumerate(todo, 1):
        if progress:
            progress(i, len(todo), ds)
        try:
            rows = psx_source.fetch_summary(ds)
            consecutive_err = 0
        except Exception as e:
            consecutive_err += 1
            stats["errors"].append(str(e)[:120])
            if consecutive_err >= 5:
                stats["errors"].append("PSX downloads unreachable; stopping early")
                break
            continue
        if rows:
            fetched[ds] = rows
            done[ds] = "ok"
            stats["days_fetched"] += 1
        else:
            if ds != today:                # today's file may simply not be published yet
                done[ds] = "none"
            stats["days_none"] += 1
        time.sleep(db.get_setting("psx_delay_sec") * 0.6)
    names = {}
    if fetched:
        bars_by = {s: xmlstore.load_history(s)[0] for s in symbols}
        for ds in sorted(fetched):
            for r in fetched[ds]:
                s = r["symbol"]
                if s in bars_by:
                    a, adj = merge_day(bars_by[s], r)
                    stats["bars_added"] += a
                    stats["adjusted"] += adj
                    names[s] = (r["name"], r["sector"])
        for s, bars in bars_by.items():
            if bars and any(not b["provisional"] for b in bars):
                xmlstore.save_history(s, bars, "psx-summary", eod_fetched=True)
        with db.tx() as c:
            for s, (name, sector) in names.items():
                c.execute("UPDATE companies SET name=COALESCE(NULLIF(name,''),?), sector=? WHERE symbol=?", (name, sector, s))
    xmlstore.save_pairs("summary_done", sorted(done.items()))
    return stats


# ---------------------------------------------------------------- full-history backfill from the PSX data portal
MIN_FULL_BARS = 200            # a full 200-day average (Score Lab and Asad already run from 120 stored days; this is what the backfill tops stocks up to)
JUMP_UP, JUMP_DOWN = 1.0925, 0.915   # one-day moves beyond this are not possible inside the 7.5% circuit: a bonus or split in unadjusted prices
_bf_lock = threading.Lock()
_bf_state = {"running": False, "done": 0, "total": 0, "message": "", "added": 0, "failed": 0, "finished": None, "errors": []}


def _scale(bars, f, before):
    for b in bars:
        if b["d"] < before:
            for k in ("c", "o", "h", "l"):
                if b.get(k) is not None:
                    b[k] = round(b[k] * f, 4)


def _unsplit(bars):
    """The portal's prices are as traded, so a bonus or split shows up as a one-day cliff. Rescale the earlier bars to remove each cliff
    (the same idea as the LDCP adjustment of the daily files). Only a one-day move the circuit breaker would not allow counts; a small
    bonus issue (under about 9%) cannot be told from a normal price move and is left alone. Returns the number of cliffs removed."""
    n = 0
    for i in range(len(bars) - 1, 0, -1):
        prev, cur = bars[i - 1]["c"], bars[i]["c"]
        if prev > 0 and cur > 0 and not (JUMP_DOWN <= cur / prev <= JUMP_UP):
            _scale(bars[:i], cur / prev, bars[i]["d"])
            n += 1
    return n


def merge_eod(bars, eod, keep=None):
    """Merge the portal's daily bars into a symbol's stored bars (in place).

    Official daily-file bars are never replaced (they carry the day's high and low); a missing day is added, and a stored bar without an open takes
    the portal's. The portal's older bars are first rescaled to meet the stored ones (the stored bars were adjusted for bonus and split issues
    already). Returns {"added", "opened", "adjusted"}."""
    eod = [dict(b) for b in eod]
    adjusted = _unsplit(eod)
    have = {b["d"]: b for b in bars}
    seam = next((b for b in eod if b["d"] in have and not have[b["d"]]["provisional"] and have[b["d"]]["c"] > 0), None)
    if seam:                                        # the first day both sources know: the stored price is the truth
        f = have[seam["d"]]["c"] / seam["c"]
        if abs(f - 1) > ADJ_TOLERANCE:
            _scale(eod, f, "9999-12-31")
            adjusted += 1
    added = opened = 0
    for b in eod:
        cur = have.get(b["d"])
        if cur is None:
            row = {"d": b["d"], "c": b["c"], "v": b.get("v", 0), "provisional": False}
            for k in ("o", "h", "l"):
                if b.get(k):
                    row[k] = b[k]
            bars.append(row)
            have[b["d"]] = row
            added += 1
        elif cur["provisional"]:
            cur.update(c=b["c"], v=b.get("v") or cur.get("v", 0), provisional=False)
            for k in ("o", "h", "l"):
                if b.get(k):
                    cur[k] = b[k]
            added += 1
        elif cur.get("o") is None and b.get("o"):
            cur["o"] = b["o"]
            opened += 1
    bars.sort(key=lambda x: x["d"])
    if keep and len(bars) > keep:
        del bars[:len(bars) - keep]
    return {"added": added, "opened": opened, "adjusted": adjusted}


def backfill_symbol(symbol, keep=None):
    """Fetch one stock's full daily history from the PSX portal and store it. Returns the merge counts plus the bar count now stored."""
    keep = keep or db.get_setting("backfill_bars")
    eod = psx_source.fetch_eod(symbol)
    bars, _ = xmlstore.load_history(symbol)
    res = merge_eod(bars, eod, keep=max(int(keep), 250))
    if bars and any(not b["provisional"] for b in bars):
        xmlstore.save_history(symbol, bars, "psx-eod", eod_fetched=True)
    try:
        from . import universe
        universe._classify_one(symbol, db.get_kv("kmiall_loaded", False))
    except Exception:
        log.exception("classify after backfill %s", symbol)
    res["bars"] = len(bars)
    return res


def short_of_history(min_bars=MIN_FULL_BARS):
    """Symbols whose stored history is shorter than `min_bars` days, shortest first."""
    return [r["symbol"] for r in db.rows("SELECT symbol FROM companies WHERE COALESCE(bars,0)<? ORDER BY COALESCE(bars,0), symbol", (min_bars,))]


def backfill_state():
    with _bf_lock:
        return dict(_bf_state, errors=list(_bf_state["errors"]), short=len(short_of_history()),
                    total_stocks=(db.row("SELECT COUNT(*) n FROM companies") or {"n": 0})["n"])


def backfill(symbols=None, progress=None, only_short=True):
    """Backfill many stocks one after another (gently: the portal is asked once per stock with a short pause). A stock that fails is skipped."""
    syms = list(symbols) if symbols else (short_of_history() if only_short else [r["symbol"] for r in db.rows("SELECT symbol FROM companies ORDER BY symbol")])
    out = {"stocks": len(syms), "added": 0, "failed": 0, "errors": []}
    for i, s in enumerate(syms, 1):
        if progress:
            progress(i, len(syms), s)
        try:
            r = backfill_symbol(s)
            out["added"] += r["added"]
        except Exception as e:
            out["failed"] += 1
            if len(out["errors"]) < 5:
                out["errors"].append(f"{s}: {str(e)[:120]}")
        if not config.demo_mode():
            time.sleep(db.get_setting("psx_delay_sec"))
    return out


def start_backfill(symbols=None, only_short=True):
    """Run the backfill in a background thread. Returns False when one is already running."""
    with _bf_lock:
        if _bf_state["running"]:
            return False
        _bf_state.update(running=True, done=0, total=0, message="Starting...", added=0, failed=0, errors=[], finished=None)

    def prog(i, n, s):
        with _bf_lock:
            _bf_state.update(done=i, total=n, message=f"Fetching {s} ({i}/{n})")

    def work():
        try:
            r = backfill(symbols, prog, only_short=only_short)
            msg = f"{r['stocks']} stocks checked, {r['added']} daily bars added" + (f", {r['failed']} could not be fetched" if r["failed"] else "")
            with _bf_lock:
                _bf_state.update(running=False, message=msg, added=r["added"], failed=r["failed"], errors=r["errors"], finished=iso())
            db.set_kv("backfill_last_at", iso())
            from . import health
            if r["failed"] and r["failed"] >= max(1, r["stocks"] // 2):
                health.fail("psx_backfill", f"{r['failed']} of {r['stocks']} stocks could not be fetched, for example {r['errors'][0] if r['errors'] else ''}")
            else:
                health.ok("psx_backfill")
            db.log_event(0, "system", "History backfill: " + msg, {"children": [{"t": msg, "k": "info"}] + [{"t": e, "k": "warn"} for e in r["errors"][:3]]})
        except Exception as e:
            log.exception("backfill")
            with _bf_lock:
                _bf_state.update(running=False, message=f"Backfill failed: {e}", finished=iso())

    threading.Thread(target=work, daemon=True, name="backfill").start()
    return True


def maybe_daily():
    """Called every minute by the scheduler: once a day, backfill the stocks that are short of history (when the setting is on)."""
    if not db.get_setting("backfill_auto") or _bf_state["running"]:
        return False
    la = db.get_kv("backfill_last_at", None)
    from .util import age_minutes
    if la is not None and (age_minutes(la) or 0) < 20 * 60:
        return False
    if not short_of_history():
        db.set_kv("backfill_last_at", iso())
        return False
    return start_backfill()
