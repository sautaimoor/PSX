"""One page about one stock: price, performance, technical and fundamental facts.

Price and fundamentals come from the PSX company page (dps.psx.com.pk), performance and the own indicators from the
stored daily closes, the verdict from Investing.com when it is available. Nothing here places an order, and the
fundamental check is a plain checklist of facts, not a rating or a forecast.
"""
import logging
import re
import statistics
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from . import config, db, indicators as ind, psx_source, signals, urls, xmlstore
from .util import iso, now_pkt, safe_symbol, parse_iso

log = logging.getLogger(__name__)

TTL_HOURS = 6
_PERIODS = (("1 week", 5), ("1 month", 21), ("3 months", 63), ("6 months", 126), ("1 year", 252))


# ---------------- PSX company page ----------------
def num(txt):
    """'1,234.5' -> 1234.5, '(706,496)' -> -706496, '5.60%' -> 5.6, anything else -> None."""
    if txt is None:
        return None
    t = str(txt).replace(",", "").replace("%", "").replace("Rs.", "").strip()
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()").strip()
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def _pair(txt):
    m = re.findall(r"-?\d[\d,]*\.?\d*", txt or "")
    return (num(m[0]), num(m[1])) if len(m) >= 2 else (None, None)


def _table(tbl):
    if tbl is None:
        return {"columns": [], "rows": []}
    cols = [th.get_text(strip=True) for th in tbl.select("thead th")][1:]
    rows = []
    for tr in tbl.select("tbody tr"):
        tds = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(tds) >= 2:
            rows.append({"label": tds[0], "values": [num(x) for x in tds[1:]]})
    return {"columns": cols, "rows": rows}


def parse_company(html):
    """Read the PSX company page by its labels. Missing parts come back as None / empty, never as an error."""
    soup = BeautifulSoup(html or "", "html.parser")
    out = {}
    el = soup.select_one(".quote__name")
    out["name"] = el.get_text(" ", strip=True) if el else None
    if not out["name"] and soup.title:                                   # "DINT - Stock quote for Din Textile Mills Limited - Pakistan Stock ..."
        m = re.search(r"Stock quote for (.+?)\s+-\s+Pakistan", soup.title.get_text(" ", strip=True))
        out["name"] = m.group(1).strip() if m else None
    el = soup.select_one(".quote__sector")
    out["sector"] = el.get_text(" ", strip=True).title() if el else None
    el = soup.select_one(".quote__close")
    out["price"] = num(el.get_text()) if el else None
    el = soup.select_one(".change__value")
    cv = num(el.get_text()) if el else None
    el = soup.select_one(".change__percent")
    cp = num(re.sub(r"[()\s]", "", el.get_text())) if el else None
    neg = bool(soup.select_one(".quote__change.change__text--neg"))
    out["change"] = -abs(cv) if (cv is not None and neg) else cv
    out["change_pct"] = -abs(cp) if (cp is not None and neg) else cp
    el = soup.select_one(".quote__date")
    out["as_of"] = el.get_text(" ", strip=True).replace("As of", "").strip() if el else None
    stats = {}
    for it in soup.select(".stats_item"):
        lab, val = it.select_one(".stats_label"), it.select_one(".stats_value")
        if not lab or not val:
            continue
        key = re.sub(r"[\s*^]+$", "", re.sub(r"\s+", " ", lab.get_text(" ", strip=True)).lower()).strip()
        rng = val.select_one(".numRange")
        if rng is not None and rng.get("data-low"):
            stats.setdefault(key, (num(rng.get("data-low")), num(rng.get("data-high"))))
        else:
            stats.setdefault(key, val.get_text(" ", strip=True))
    g = lambda k: stats.get(k) if not isinstance(stats.get(k), tuple) else None
    pair = lambda k: ({"low": stats[k][0], "high": stats[k][1]} if isinstance(stats.get(k), tuple) and None not in stats[k] else None)
    out.update(open=num(g("open")), high=num(g("high")), low=num(g("low")), volume=num(g("volume")), ldcp=num(g("ldcp")),
               bid=num(g("bid price")), ask=num(g("ask price")), bid_volume=num(g("bid volume")), ask_volume=num(g("ask volume")),
               day_range=pair("day range"), week52=pair("52-week range"), circuit=pair("circuit breaker"),
               pe=num(g("p/e ratio (ttm)")), change_1y_pct=num(g("1-year change")), change_ytd_pct=num(g("ytd change")))
    eq = {}
    for it in soup.select("#equity .stats_item"):
        lab, val = it.select_one(".stats_label"), it.select_one(".stats_value")
        if lab and val:
            k = re.sub(r"\s+", " ", lab.get_text("", strip=True).lower())
            k = "free float %" if (k == "free float" and "%" in val.get_text()) else k
            eq.setdefault(k, val.get_text(strip=True))
    cap_k = num(next((v for k, v in eq.items() if k.startswith("market cap")), None))
    out["market_cap"] = round(cap_k * 1000) if cap_k is not None else None             # PKR (the page shows thousands)
    out["shares"] = num(eq.get("shares"))
    out["face_value"] = num(eq.get("face value"))
    out["free_float_pct"] = num(eq.get("free float %"))
    out["free_float_shares"] = num(eq.get("free float"))
    fin = soup.select("#financialTab table")
    out["financials_annual"] = _table(fin[0] if len(fin) > 0 else None)
    out["financials_quarterly"] = _table(fin[1] if len(fin) > 1 else None)
    out["ratios"] = _table(soup.select_one("#ratios table"))
    pay = []
    for tr in soup.select("#payouts tbody tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) >= 3:
            pay.append({"date": tds[0], "result": tds[1], "details": tds[2], "book_closure": tds[3] if len(tds) > 3 else ""})
    out["payouts"] = pay
    desc = fy = None
    for h in soup.select("#profile h1,#profile h2,#profile h3,#profile h4,#profile div,#profile span,#profile p,#profile td"):
        t = h.get_text(" ", strip=True).lower()
        nxt = h.find_next_sibling()
        if t == "business description" and nxt:
            desc = nxt.get_text(" ", strip=True)
        elif t == "fiscal year end" and nxt:
            fy = nxt.get_text(" ", strip=True)
    out["description"], out["fiscal_year_end"] = desc, fy
    return out


def _fetch_html(symbol):
    return psx_source._get(urls.build("psx_company", symbol=symbol))


def company(symbol, force=False):
    """Parsed PSX company page, cached for a few hours. Raises psx_source.PSXError when it cannot be read and nothing is cached."""
    symbol = safe_symbol(symbol)
    cached = db.get_kv("stk:" + symbol)
    if cached and not force:
        t = parse_iso(cached.get("ts"))
        if t and (now_pkt() - t) < timedelta(hours=TTL_HOURS):
            return {**cached["data"], "fetched": cached["ts"], "cached": True}
    try:
        data = parse_company(_fetch_html(symbol))
        if not data.get("price") and not data.get("financials_annual", {}).get("rows"):
            raise psx_source.PSXError(f"{symbol}: the PSX page had no company data")
    except Exception as e:
        if cached:
            return {**cached["data"], "fetched": cached["ts"], "cached": True, "stale_note": f"Could not refresh ({e}); showing the last copy."}
        raise
    ts = iso()
    db.set_kv("stk:" + symbol, {"ts": ts, "data": data})
    if data.get("name"):
        with db.tx() as c:
            c.execute("UPDATE companies SET name=? WHERE symbol=? AND (name IS NULL OR name='' OR name=symbol)", (data["name"], symbol))
    return {**data, "fetched": ts, "cached": False}


# ---------------- performance (stored closes) ----------------
def performance(symbol):
    bars, _ = xmlstore.load_history(symbol)
    closes = [b["c"] for b in bars]
    out = {"bars": len(bars), "first": bars[0]["d"] if bars else None, "last": bars[-1]["d"] if bars else None, "returns": [],
           "ytd_pct": None, "high_52w": None, "low_52w": None, "drawdown_pct": None, "volatility_pct": None, "from_high_pct": None}
    if len(closes) < 2:
        return out
    last = closes[-1]
    for label, n in _PERIODS:
        base = closes[-1 - n] if len(closes) > n else None
        out["returns"].append({"period": label, "pct": round((last / base - 1) * 100, 2) if base else None,
                               "bars_needed": n, "enough": base is not None})
    year = bars[-1]["d"][:4]
    prev = [b for b in bars if b["d"][:4] < year]
    if prev:
        out["ytd_pct"] = round((last / prev[-1]["c"] - 1) * 100, 2)
    w = closes[-252:]
    out["high_52w"], out["low_52w"] = max(w), min(w)
    peak, dd = w[0], 0.0
    for c in w:
        peak = max(peak, c)
        dd = min(dd, c / peak - 1)
    out["drawdown_pct"] = round(dd * 100, 2)
    out["from_high_pct"] = round((last / max(w) - 1) * 100, 2)
    vol = ind.volatility_pct(closes)
    out["volatility_pct"] = round(vol, 2) if vol is not None else None
    return out


# ---------------- technical ----------------
def technical(symbol, refresh=False):
    bars, _ = xmlstore.load_history(symbol)
    closes = [b["c"] for b in bars]
    out = {"verdict": None, "source": None, "source_label": None, "asof": None, "rsi": None, "macd": None, "ma_buy": None, "ma_sell": None,
           "ind_buy": None, "ind_sell": None, "note": None, "own": {}}
    sig = None
    if refresh:
        try:
            sig = signals.get_signal(symbol, force=True)
        except Exception as e:
            if db.get_setting("show_investing_warnings"):
                out["note"] = f"Could not refresh signal: {e}"
    sig = signals.best(symbol) or (sig if isinstance(sig, dict) else None)
    if sig:
        src = sig.get("source") or ""
        out.update(verdict=sig.get("verdict"), source=src, asof=sig.get("ts"), rsi=sig.get("rsi"), macd=sig.get("macd"),
                   ma_buy=sig.get("ma_buy"), ma_sell=sig.get("ma_sell"), ind_buy=sig.get("ind_buy"), ind_sell=sig.get("ind_sell"))
        out["from_investing"] = src.startswith("investing")
        out["source_label"] = "Investing.com" if out["from_investing"] else ("Demo" if src == "demo" else "PSX technical algorithm")
    own = {}
    if len(closes) >= 20:
        last = closes[-1]
        tm = ind.evaluate_trend_momentum(bars)
        tsig = tm["signal"]
        own = {"price": last, "sma20": ind.sma(closes, 20), "sma50": ind.sma(closes, 50), "sma200": ind.sma(closes, 200),
               "rsi14": ind.rsi(closes), "support_20d": min(closes[-20:]), "resistance_20d": max(closes[-20:]),
               "adx": tsig.get("adx"), "atr_pct": tsig.get("atr_pct"), "vol_ratio": tsig.get("vol_ratio"),
               "algo_action": tm["action"], "algo_score": tm["score"], "algo_reasons": tm["reasons"],
               "indicators": tsig.get("indicators", {})}
        s50, s200 = own["sma50"], own["sma200"]
        if s50 and s200:
            own["trend"] = "Uptrend" if last > s50 > s200 else "Downtrend" if last < s50 < s200 else "Mixed"
        elif s50:
            own["trend"] = "Above its 50-day average" if last > s50 else "Below its 50-day average"
        else:
            own["trend"] = "Not enough history"
        r = own["rsi14"]
        own["rsi_zone"] = None if r is None else "Overbought (above 70)" if r >= 70 else "Oversold (below 30)" if r <= 30 else "Neutral"
        for k in ("sma20", "sma50", "sma200", "rsi14", "support_20d", "resistance_20d"):
            if own.get(k) is not None:
                own[k] = round(own[k], 2)
    out["own"] = own
    return out


# ---------------- fundamentals checklist ----------------
def _row(table, *names):
    for r in table.get("rows", []):
        if any(r["label"].lower().startswith(n) for n in names):
            return r
    return None


def assess(f):
    """Plain checklist of facts from the PSX page. Each line is good / watch / concern with the number behind it."""
    items = []
    add = lambda level, topic, text: items.append({"level": level, "topic": topic, "text": text})
    ann = f.get("financials_annual") or {}
    if not ann.get("rows") and f.get("pe") is None and not f.get("market_cap"):          # an unreadable page must not look like a verdict
        return {"items": [], "good": 0, "watch": 0, "concern": 0, "summary": "No data"}
    cols = ann.get("columns") or []
    eps = _row(ann, "eps")
    if eps and eps["values"] and eps["values"][0] is not None:
        v = eps["values"][0]
        yr = cols[0] if cols else "latest year"
        prior = [x for x in eps["values"][1:4] if x is not None]
        if v > 0:
            add("good", "Profit", f"Profitable in {yr}: EPS {v:g}." + (f" Earlier years: {', '.join(f'{x:g}' for x in prior)}." if prior else ""))
        else:
            add("concern", "Profit", f"Loss in {yr}: EPS {v:g}.")
        losses = sum(1 for x in eps["values"] if x is not None and x < 0)
        if v > 0 and losses >= 2:
            add("watch", "Track record", f"{losses} of the last {len(eps['values'])} years were loss-making, so the recovery is recent.")
    q = _row(f.get("financials_quarterly") or {}, "eps")
    if q and q["values"] and q["values"][0] is not None:
        qc = (f["financials_quarterly"].get("columns") or ["latest quarter"])[0]
        add("good" if q["values"][0] > 0 else "concern", "Latest quarter", f"{qc}: EPS {q['values'][0]:g}.")
    rat = f.get("ratios") or {}
    nm = _row(rat, "net profit margin")
    if nm and nm["values"] and nm["values"][0] is not None:
        v = nm["values"][0]
        add("good" if v >= 5 else "watch" if v > 0 else "concern", "Net margin", f"{v:g}% of sales is left as profit" + (" (thin)." if 0 < v < 5 else "."))
    gm = _row(rat, "gross profit margin")
    if gm and len([x for x in gm["values"] if x is not None]) >= 2 and gm["values"][0] is not None:
        a, b = gm["values"][0], next((x for x in gm["values"][1:] if x is not None), None)
        if b is not None:
            add("good" if a > b else "watch", "Gross margin", f"{a:g}% against {b:g}% the year before ({'improving' if a > b else 'falling'}).")
    pe = f.get("pe")
    if pe is None:
        add("watch", "Valuation", "No P/E shown, usually because earnings are negative or not reported.")
    elif pe <= 0:
        add("concern", "Valuation", f"P/E {pe:g}: negative earnings.")
    else:
        add("good" if pe < 10 else "watch" if pe <= 20 else "concern", "Valuation",
            f"P/E {pe:g} (" + ("low" if pe < 10 else "moderate" if pe <= 20 else "high") + " by a simple rule of thumb: under 10 low, over 20 high). Compare with companies in the same sector.")
    pay = f.get("payouts") or []
    add("good" if pay else "watch", "Dividends", f"{len(pay)} payout(s) listed on the PSX page, latest {pay[0]['date']}." if pay else "No payout is listed on the PSX page.")
    ff = f.get("free_float_pct")
    if ff is not None:
        add("good" if ff >= 25 else "watch" if ff >= 10 else "concern", "Free float", f"{ff:g}% of shares are freely traded" + (" - trading can be thin and prices jumpy." if ff < 25 else "."))
    mc = f.get("market_cap")
    if mc:
        add("good" if mc >= 100e9 else "watch" if mc >= 10e9 else "concern", "Size", f"Market value about PKR {mc / 1e9:,.1f} billion" + (" (small company)." if mc < 10e9 else "."))
    g = sum(1 for i in items if i["level"] == "good")
    c = sum(1 for i in items if i["level"] == "concern")
    w = sum(1 for i in items if i["level"] == "watch")
    summary = "Mostly solid" if g >= 2 * (c + w) and c == 0 else "Weak" if c >= g and c >= 2 else "Mixed"
    return {"items": items, "good": g, "watch": w, "concern": c, "summary": summary if items else "No data"}


# ---------------- the page ----------------
def _nccpl(symbol):
    """What the clearing house says about the stock (VaR, haircut, % settled in investor accounts, % of free float financed). Display only."""
    try:
        from . import nccpl
        return nccpl.signals_for([symbol]).get(symbol) or None
    except Exception:
        return None


def view(symbol, refresh=False):
    symbol = safe_symbol(symbol)
    co = db.row("SELECT * FROM companies WHERE symbol=?", (symbol,))
    if not co:
        raise ValueError(f"{symbol} is not in the discovered universe")
    perf = performance(symbol)
    fund, note = None, None
    if config.demo_mode():
        note = "Demo mode does not contact the PSX company page, so fundamentals are not shown."
    else:
        try:
            fund = company(symbol, force=refresh)
        except Exception as e:
            note = f"Fundamentals could not be read from the PSX company page right now ({e})."
    price = (fund or {}).get("price")
    if price is None and co["price_p"] is not None:
        price = co["price_p"] / 100.0
    wk = (fund or {}).get("week52") or ({"low": perf["low_52w"], "high": perf["high_52w"]} if perf["high_52w"] else None)
    room = None
    if price and wk and wk.get("high") and wk.get("low"):
        room = {"to_52w_high_pct": round((wk["high"] / price - 1) * 100, 1), "above_52w_low_pct": round((price / wk["low"] - 1) * 100, 1),
                "position_pct": round((price - wk["low"]) / (wk["high"] - wk["low"]) * 100, 1) if wk["high"] > wk["low"] else None,
                "source": "PSX 52-week range" if (fund or {}).get("week52") else "your stored closing prices"}
    try:
        from . import dayscore
        zone = dayscore.zone_for(symbol)
    except Exception:
        log.exception("score zone for %s", symbol)
        zone = None                                                 # extra information: never break Stock Detail
    return {
        "score_zone": zone,
        "symbol": symbol, "name": (fund or {}).get("name") or co["name"], "sector": (fund or {}).get("sector") or co["sector"],
        "tier": co["tier"], "shariah": co["shariah"],
        "indices": [n for n, k in (("KSE-100", "in_kse100"), ("KSE-30", "in_kse30"), ("KMI-30", "in_kmi30"), ("All Shares Islamic", "in_kmiall"), ("PSX Div 20", "in_psxdiv20")) if co[k]],
        "price": {"last": price, "change": (fund or {}).get("change"), "change_pct": (fund or {}).get("change_pct") if fund else co["change_pct"],
                  "as_of": (fund or {}).get("as_of") or co["quote_updated"], "open": (fund or {}).get("open"), "high": (fund or {}).get("high"),
                  "low": (fund or {}).get("low"), "volume": (fund or {}).get("volume") or co["volume"], "ldcp": (fund or {}).get("ldcp"),
                  "bid": (fund or {}).get("bid"), "ask": (fund or {}).get("ask"), "day_range": (fund or {}).get("day_range"),
                  "week52": wk, "circuit": (fund or {}).get("circuit"), "source": "PSX company page" if fund else "stored quote"},
        "upside": {"room": room,
                   "investing_pro": "The blurred Upside column on Investing.com is an InvestingPro (paid) fair-value estimate. It is not in the free page, so it cannot be shown here. "
                                    "Room to the 52-week high is the nearest free measure, and it is a price level, not a forecast."},
        "performance": {**perf, "psx_1y_pct": (fund or {}).get("change_1y_pct"), "psx_ytd_pct": (fund or {}).get("change_ytd_pct")},
        "technical": technical(symbol, refresh),
        "fundamental": {"available": bool(fund), "note": note or (fund or {}).get("stale_note"), "fetched": (fund or {}).get("fetched"),
                        "pe": (fund or {}).get("pe"), "market_cap": (fund or {}).get("market_cap"), "shares": (fund or {}).get("shares"),
                        "free_float_pct": (fund or {}).get("free_float_pct"), "face_value": (fund or {}).get("face_value"),
                        "fiscal_year_end": (fund or {}).get("fiscal_year_end"), "description": (fund or {}).get("description"),
                        "annual": (fund or {}).get("financials_annual"), "quarterly": (fund or {}).get("financials_quarterly"),
                        "ratios": (fund or {}).get("ratios"), "payouts": (fund or {}).get("payouts") or [],
                        "check": assess(fund) if fund else None},
        "nccpl": _nccpl(symbol),
        "links": {"psx": urls.build("psx_company", symbol=symbol)},
        "asof": iso(),
    }
