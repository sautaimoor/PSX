"""Server-side test of each configured URL (uses the same clients and parsers as the real app)."""
import re
import time
from . import config, db, urls, psx_source, investing, history
from .util import iso


def _run(src_id):
    s = urls.BY_ID[src_id]
    if config.demo_mode():
        return True, "demo mode (no network)"
    if src_id == "psx_index":
        rows = psx_source.fetch_index(s["sample"]["code"])
        return True, f"{len(rows)} companies parsed, e.g. {rows[0]['symbol']} {rows[0]['price']}"
    if src_id == "psx_screener":
        rows = psx_source.fetch_market_watch()
        return True, f"{len(rows)} symbols parsed"
    if src_id == "psx_summary":
        for ds in reversed(history._candidate_dates(10)):
            rows = psx_source.fetch_summary(ds)
            if rows:
                return True, f"{len(rows)} symbols for {ds}, e.g. {rows[0]['symbol']} close {rows[0]['close']}"
        return False, "no daily file found in the last 10 days"
    if src_id == "psx_company":
        html = psx_source._get(urls.build("psx_company", symbol=s["sample"]["symbol"]))
        t = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
        return True, "page title: " + (t.group(1).strip()[:80] if t else "-")
    if src_id == "inv_technical":
        p = investing.fetch_technical(s["sample"]["slug"])
        return True, f"ticker {p['ticker']}, daily verdict {p['verdict']}, RSI {p['rsi']}, MA {p['ma_buy']}b/{p['ma_sell']}s"
    if src_id == "inv_page":
        html = investing.http_get(urls.build("inv_page", slug=s["sample"]["slug"]))
        m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
        return bool(m), "page heading: " + (re.sub(r"<.*?>", "", m.group(1)).strip()[:60] if m else "not found")
    if src_id == "inv_news":
        items = investing.fetch_news(s["sample"]["slug"])
        return bool(items), f"{len(items)} headlines" + (f", first: {items[0]['title'][:60]}" if items else "")
    if src_id.startswith("inv_components"):
        rows = investing.parse_components(investing.http_get(urls.build(src_id)))
        return bool(rows), f"{len(rows)} companies, e.g. {rows[0][0]} -> {rows[0][1]}" if rows else "no companies parsed"
    if src_id == "inv_idx_overview":
        html = investing.http_get(urls.build(src_id))
        return True, f"page loaded ({len(html)//1024} KB)"
    if src_id.startswith("inv_idx_"):
        v = investing.parse_last_price(investing.http_get(urls.build(src_id)))
        return bool(v and v.get("last")), (f"last {v['last']} ({v.get('change_pct')}%)" if v and v.get("last") else "could not read the index level")
    raise ValueError(src_id)


def check(src_id):
    t0 = time.time()
    try:
        ok, detail = _run(src_id)
    except investing.Blocked as e:
        ok, detail = False, f"Blocked by Investing.com ({e}). The app will retry later."
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"[:300]
    res = {"ok": bool(ok), "detail": detail, "ms": int((time.time() - t0) * 1000), "ts": iso()}
    db.set_kv("urlcheck:" + src_id, res)
    return res
