"""Price history from PSX's official daily "Market Summary (Closing)" downloads.

One small ZIP per trading day (all symbols) -> per-symbol XML history in data/history.
PSX's own LDCP (previous close, adjusted on ex-dates) is compared with our stored previous close:
a difference means a bonus/split/dividend, and earlier bars are rescaled so indicators don't see fake crashes.
"""
import logging
import time
from datetime import timedelta
from . import config, db, psx_source, xmlstore, demo
from .util import now_pkt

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
