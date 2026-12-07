"""Dynamic company discovery: index membership, history, volatility, tiers, Shariah tags, live quotes."""
import logging
import threading
import time
from . import config, db, psx_source, xmlstore, history, urls, indicators as ind, classify, signals, health
from .util import to_p, iso, now_pkt, age_minutes

log = logging.getLogger("psx.universe")
_lock = threading.Lock()


def _set_status(**kw):
    st = db.get_kv("universe_status", {}) or {}
    st.update(kw)
    db.set_kv("universe_status", st)


def status():
    return db.get_kv("universe_status", {}) or {}


def _fetch_flags():
    """Fetch all index tables. Returns (rows_by_symbol, kmiall_loaded, errors)."""
    rows, errors = {}, []
    codes = list(config.CORE_INDICES)
    kmi_code = db.get_setting("kmi_all_code")
    cand = [kmi_code] + [c for c in config.KMI_ALL_CANDIDATES if c != kmi_code]
    kmiall_loaded = False
    for code, flag in codes:
        try:
            for r in psx_source.fetch_index(code):
                d = rows.setdefault(r["symbol"], {"symbol": r["symbol"], "name": None})
                d[flag] = 1
                d.update({k: r[k] for k in ("price", "change_pct", "volume") if r.get(k) is not None})
                d["name"] = d["name"] or r.get("name")
        except Exception as e:
            errors.append(f"{code}: {e}")
    for code in cand:
        try:
            for r in psx_source.fetch_index(code):
                d = rows.setdefault(r["symbol"], {"symbol": r["symbol"], "name": None})
                d["in_kmiall"] = 1
                d.update({k: r[k] for k in ("price", "change_pct", "volume") if r.get(k) is not None})
                d["name"] = d["name"] or r.get("name")
            kmiall_loaded = True
            if code != kmi_code:
                db.set_setting("kmi_all_code", code)
            break
        except Exception as e:
            errors.append(f"{code}: {e}")
    if db.get_setting("universe") == "all":
        try:
            for r in psx_source.fetch_market_watch():
                d = rows.setdefault(r["symbol"], {"symbol": r["symbol"], "name": None})
                d.update({k: r[k] for k in ("price", "change_pct", "volume") if r.get(k) is not None})
                d["name"] = d["name"] or r.get("name")
        except Exception as e:
            errors.append(f"market-watch: {e}")
    return rows, kmiall_loaded, errors


def _upsert_quote(c, d, now_s, today):
    price_p = to_p(d["price"]) if d.get("price") else None
    c.execute(
        "INSERT INTO companies(symbol,name,in_kse100,in_kse30,in_kmi30,in_kmiall,in_psxdiv20,price_p,change_pct,volume,quote_updated)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
        "name=COALESCE(NULLIF(excluded.name,''), companies.name), "
        "in_kse100=MAX(companies.in_kse100,excluded.in_kse100), in_kse30=MAX(companies.in_kse30,excluded.in_kse30), "
        "in_kmi30=MAX(companies.in_kmi30,excluded.in_kmi30), in_kmiall=MAX(companies.in_kmiall,excluded.in_kmiall), "
        "in_psxdiv20=MAX(companies.in_psxdiv20,excluded.in_psxdiv20), "
        "price_p=COALESCE(excluded.price_p, companies.price_p), change_pct=COALESCE(excluded.change_pct, companies.change_pct), "
        "volume=COALESCE(excluded.volume, companies.volume), quote_updated=excluded.quote_updated",
        (d["symbol"], d.get("name"), d.get("in_kse100", 0), d.get("in_kse30", 0), d.get("in_kmi30", 0),
         d.get("in_kmiall", 0), d.get("in_psxdiv20", 0), price_p, d.get("change_pct"), d.get("volume"), now_s))


def refresh_universe(force_history=False):
    """Full discovery. Heavy (one EOD request per company); runs in the background daily."""
    if not _lock.acquire(blocking=False):
        return {"skipped": "already running"}
    try:
        _set_status(running=True, started=iso(), message="Fetching index constituents…")
        rows, kmiall_loaded, errors = _fetch_flags()
        if not rows:
            _set_status(running=False, message="PSX unreachable: " + "; ".join(errors)[:300], ok=False)
            health.fail("psx_discovery", "PSX unreachable: " + "; ".join(errors)[:250])
            db.log_event(0, "alert", "Could not reach PSX to refresh market data", {"children": [{"t": e, "k": "warn"} for e in errors[:3]]})
            raise psx_source.PSXError("No companies discovered: " + "; ".join(errors)[:300])
        now_s, today = iso(), now_pkt().date().isoformat()
        with db.tx() as c:
            for d in rows.values():
                _upsert_quote(c, d, now_s, today)
        db.set_kv("kmiall_loaded", bool(kmiall_loaded))
        syms = sorted(rows)
        for sym in syms:        # keep today's live price as a provisional bar until the official file is published
            if rows[sym].get("price"):
                xmlstore.upsert_bar(sym, today, rows[sym]["price"], rows[sym].get("volume"))
        _set_status(message="Downloading PSX daily price files…")

        def prog(i, n, ds):
            _set_status(message=f"Downloading PSX daily files {i}/{n} ({ds})", progress=i, total=n)

        hs = history.sync(syms, progress=prog, force=force_history)
        for i, sym in enumerate(syms, 1):
            _set_status(message=f"Rating companies {i}/{len(syms)}", progress=i, total=len(syms))
            _classify_one(sym, kmiall_loaded)
        if not config.demo_mode() and signals.signal_source_mode() != "psx":      # match every company to its Investing.com page when enabled
            try:
                from . import investing
                _set_status(message="Matching companies to Investing.com pages...")
                investing.auto_map_all()
            except Exception as e:      # blocked / offline: lazy matching on first signal still works
                if db.get_setting("show_investing_warnings"):
                    errors.append(f"investing match: {str(e)[:100]}")
        hist_fail = sum(1 for sym in syms if (db.row("SELECT bars FROM companies WHERE symbol=?", (sym,)) or {}).get("bars", 0) < 30)
        errors = errors + hs["errors"][:3]
        log.info("history sync: %s", hs)
        _set_status(running=False, ok=True, finished=iso(), count=len(syms), history_failures=hist_fail,
                    errors=errors[:6], kmiall_loaded=bool(kmiall_loaded),
                    message=f"{len(syms)} companies, {hist_fail} with under 30 days of history ({hs['bars_added']} bars added, {hs['adjusted']} corporate-action adjustments)")
        db.set_kv("last_universe_at", iso())
        health.ok("psx_discovery")
        if hs["errors"]:
            health.fail("psx_history", f"{len(hs['errors'])} problem(s), for example: {hs['errors'][0]}")
        else:
            health.ok("psx_history")
        db.log_event(0, "system", f"Market data refreshed: {len(syms)} companies",
                     {"children": [{"t": f"{hs['bars_added']} new daily price bars downloaded from PSX", "k": "info"},
                                   {"t": f"{hist_fail} companies still have fewer than 30 days of history", "k": "warn" if hist_fail else "ok"}]
                      + [{"t": e, "k": "warn"} for e in errors[:3]]})
        return {"count": len(syms), "history_failures": hist_fail, "errors": errors}
    finally:
        _lock.release()


def _classify_one(sym, kmiall_loaded):
    bars, _ = xmlstore.load_history(sym)
    closes = [b["c"] for b in bars]
    vol = ind.volatility_pct(closes, db.get_setting("vol_window"))
    with db.tx() as c:
        r = c.execute("SELECT * FROM companies WHERE symbol=?", (sym,)).fetchone()
        if not r:
            return
        tier = classify.tier_for(vol, r["in_kse30"], r["in_psxdiv20"], r["in_kse100"])
        shar = classify.shariah_for(r["in_kmi30"], r["in_kmiall"], kmiall_loaded)
        c.execute("UPDATE companies SET volatility=?, tier=?, shariah=?, bars=?, updated=? WHERE symbol=?",
                  (vol, tier, shar, len(closes), iso(), sym))
    signals.compute_local(sym)


def refresh_quotes():
    """Cheap refresh: re-read index tables for prices, record provisional bars, recompute local signals."""
    rows, kmiall_loaded, errors = _fetch_flags()
    if not rows:
        msg = "Quote refresh failed: " + "; ".join(errors)[:300]
        health.fail("psx_quotes", msg)
        raise psx_source.PSXError(msg)
    now_s, today = iso(), now_pkt().date().isoformat()
    with db.tx() as c:
        for d in rows.values():
            _upsert_quote(c, d, now_s, today)
    for sym, d in rows.items():
        if d.get("price"):
            xmlstore.upsert_bar(sym, today, d["price"], d.get("volume"))
        signals.compute_local(sym)
    db.set_kv("last_quotes_at", iso())
    health.ok("psx_quotes")
    return {"count": len(rows), "errors": errors}


def ensure_quotes(max_age_sec=None):
    max_age_sec = max_age_sec or db.get_setting("quote_refresh_sec")
    age = age_minutes(db.get_kv("last_quotes_at", None))
    if age is None or age * 60 > max_age_sec:
        try:
            refresh_quotes()
        except Exception as e:
            log.warning("quote refresh: %s", e)
            return False
    return True


def macro_strip():
    out = []
    for label, code, src in config.MACRO_INDICES:
        item = {"label": label, "last": None, "change_pct": None,
                "psx_url": urls.build("psx_index", code=code) if code else None,
                "investing_url": urls.build(src) if src else None}
        cached = db.get_kv("macro:" + label, None)
        if cached and cached.get("last"):      # keep showing the last known level (market closed / site briefly unreachable)
            age = age_minutes(cached.get("ts"))
            item.update(last=cached["last"], change_pct=cached["change_pct"], asof=cached.get("ts"), source_asof=cached.get("source_asof"),
                        stale=bool(age is None or age > 15))
        else:
            if db.get_setting("show_investing_warnings"):
                item["error"] = db.get_kv("macro_err:" + label, None)
        out.append(item)
    return out


def refresh_macro():
    from . import investing
    for label, code, src in config.MACRO_INDICES:
        v = {"last": 45000.0, "change_pct": 0.4} if (config.demo_mode() and code) else None
        first_err = None
        if not v and src and not config.demo_mode():
            try:
                v = investing.fetch_index_value(src)
                db.set_kv("macro_err:" + label, None)
            except Exception as e:
                v = None
                first_err = str(e)[:120]
                db.set_kv("macro_err:" + label, first_err)
        pcode = config.PORTAL_INDEX.get(label) or code
        if not v and pcode and not config.demo_mode():           # no Investing.com page (PSX Div 20), or it failed: the PSX data portal home page has every index
            try:
                from . import psx_source
                v = psx_source.fetch_index_value(pcode)
                db.set_kv("macro_err:" + label, None)
            except Exception as e:
                db.set_kv("macro_err:" + label, first_err or str(e)[:120])      # the first failure is the one worth showing
        if v and v.get("last"):
            db.set_kv("macro:" + label, {"last": v["last"], "change_pct": v.get("change_pct"), "ts": iso(), "source_asof": v.get("asof")})
            if label == "KSE-100":
                today = now_pkt().date().isoformat()
                hist = [x for x in (db.get_kv("macro_hist:KSE-100", []) or []) if isinstance(x, dict) and x.get("d") != today and x.get("c")]
                hist.append({"d": today, "c": float(v["last"])})
                hist.sort(key=lambda x: x["d"])
                db.set_kv("macro_hist:KSE-100", hist[-60:])
