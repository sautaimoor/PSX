"""Investing.com access: technical verdicts, news, and PSX-symbol -> page mapping.

Requests use curl_cffi browser impersonation when available (or the optional Scrapling engine, see investing_scrapling.py),
are throttled, cached, and back off automatically when blocked (HTTP 403/429 or a Cloudflare challenge).
"""
import difflib
import random
import re
import threading
import time
from datetime import timedelta
from bs4 import BeautifulSoup
from . import config, db, xmlstore, demo, urls, symbol_catalog, health
from .util import iso, now_pkt, parse_iso, safe_symbol

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
_lock = threading.Lock()
_last_call = [0.0]


class Blocked(Exception):
    pass


class FetchError(Exception):
    pass


class ParseError(Exception):
    pass


class NoMapping(Exception):
    pass


# ---------------- transport ----------------
def blocked_until():
    return parse_iso(db.get_kv("investing_blocked_until", "") or "")


def is_blocked():
    b = blocked_until()
    return bool(b and b > now_pkt())


def _set_blocked(minutes, why):
    if not is_blocked() and db.get_setting("show_investing_warnings"):
        db.log_event(0, "alert", f"Investing.com is limiting requests - pausing them for {minutes} minutes",
                     {"children": [{"t": str(why)[:160], "k": "warn"},
                                   {"t": "Signals fall back to PSX-computed ones", "k": "info"}]})
    db.set_kv("investing_blocked_until", iso(now_pkt() + timedelta(minutes=minutes)))
    db.set_kv("investing_block_reason", why)


def _throttle():
    lo, hi = db.get_setting("investing_delay_min"), db.get_setting("investing_delay_max")
    wait = _last_call[0] + random.uniform(lo, hi) - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


_override = threading.local()


class use_engine:
    """`with use_engine("scrapling", "http"):` makes this thread's Investing.com requests use that engine without changing the saved setting."""
    def __init__(self, engine, mode="http"):
        self.engine, self.mode = engine, mode

    def __enter__(self):
        self.prev = getattr(_override, "v", None)
        _override.v = (self.engine, self.mode)

    def __exit__(self, *a):
        _override.v = self.prev


def _download(url):
    """One page download by the chosen engine. Returns (status, text)."""
    engine, mode = getattr(_override, "v", None) or (db.get_setting("investing_engine"), db.get_setting("investing_engine_mode"))
    if engine == "scrapling":
        from . import investing_scrapling
        return investing_scrapling.fetch(url, mode or "http")
    try:
        from curl_cffi import requests as cr
        r = cr.get(url, impersonate="chrome", timeout=30, headers={"Accept-Language": "en-US,en;q=0.9"})
    except ImportError:
        import requests
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=30)
    return r.status_code, r.text


def http_get(url):
    urls.check_host(url)
    if is_blocked():
        raise Blocked(f"Investing.com blocked until {iso(blocked_until())} ({db.get_kv('investing_block_reason', '')})")
    with _lock:
        _throttle()
        try:
            status, text = _download(url)
        except Exception as e:
            health.fail("investing", f"{url}: {e}")
            raise FetchError(f"{url}: {e}")
    if status == 429:
        _set_blocked(30, "HTTP 429 rate limit")
        raise Blocked("HTTP 429 from Investing.com")
    if status in (403, 503):
        _set_blocked(60, f"HTTP {status}")
        raise Blocked(f"HTTP {status} from Investing.com")
    if status != 200:
        raise FetchError(f"{url}: HTTP {status}")
    if "Just a moment" in text[:3000] or "cf-chl" in text[:5000]:
        _set_blocked(60, "Cloudflare challenge")
        raise Blocked("Cloudflare challenge page")
    db.set_kv("investing_last_ok", iso())
    health.ok("investing")
    return text


# ---------------- parsing ----------------
SIG = r"(Strong Buy|Strong Sell|Buy|Sell|Neutral|Overbought|Oversold|High Volatility|Less Volatility|Low Volatility)"
PAIR = re.compile(r"(-?\d[\d,]*\.?\d*)\s*" + SIG, re.I)
IND_NAMES = {
    "RSI": r"^RSI\s*\(?14\)?", "STOCH": r"^STOCH\s*\(?9", "STOCHRSI": r"^STOCHRSI", "MACD": r"^MACD",
    "ADX": r"^ADX", "WILLIAMS": r"^Williams", "CCI": r"^CCI", "ATR": r"^ATR", "HL": r"^Highs/?Lows",
    "UO": r"^Ultimate", "ROC": r"^ROC", "BBP": r"^Bull/?Bear",
}


def _norm_sig(s):
    s = (s or "").strip().lower()
    return {"strong buy": "Strong Buy", "buy": "Buy", "neutral": "Neutral", "sell": "Sell",
            "strong sell": "Strong Sell"}.get(s, s.title())  # Overbought/Oversold/High Volatility stay as-is


def _val(txt):
    try:
        return float(txt.replace(",", ""))
    except ValueError:
        return None


def parse_technical(html):
    """Parse an Investing.com '-technical' page. Raises ParseError if it doesn't look like one.

    Returns dict: ticker, verdict (page's overall, or derived), rsi, macd, ma_buy/ma_sell,
    ind_buy/ind_sell, indicators{}, mas{}.
    """
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    indicators, mas = {}, {}
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if not cells:
            continue
        label, rest = cells[0], " ".join(cells[1:])
        m = re.fullmatch(r"MA(5|10|20|50|100|200)", label.strip(), re.I)
        if m:
            pairs = PAIR.findall(rest)
            ent = {}
            if len(pairs) >= 1:
                ent["sma"] = (_val(pairs[0][0]), _norm_sig(pairs[0][1]))
            if len(pairs) >= 2:
                ent["ema"] = (_val(pairs[1][0]), _norm_sig(pairs[1][1]))
            if ent:
                mas["MA" + m.group(1)] = ent
            continue
        for key, pat in IND_NAMES.items():
            if re.match(pat, label.strip(), re.I) and key not in indicators:
                pr = PAIR.search(rest)
                if pr:
                    indicators[key] = {"value": _val(pr.group(1)), "signal": _norm_sig(pr.group(2))}
                break

    # counts: prefer the table rows we parsed
    ma_buy = sum(1 for e in mas.values() for v in e.values() if v[1] in ("Buy", "Strong Buy"))
    ma_sell = sum(1 for e in mas.values() for v in e.values() if v[1] in ("Sell", "Strong Sell"))
    counted = {k: v for k, v in indicators.items() if k != "ATR"}  # ATR is volatility, not direction
    ind_buy = sum(1 for v in counted.values() if v["signal"] in ("Buy", "Strong Buy"))
    ind_sell = sum(1 for v in counted.values() if v["signal"] in ("Sell", "Strong Sell"))

    # The page's own section headers, e.g. "Moving Averages: Sell Buy (2) Sell (10)". Use as cross-check only.
    page_counts = {}
    for sec, key in (("Moving Averages", "ma"), ("Technical Indicators", "ind")):
        m = re.search(sec + r":?\s*" + SIG + r"?\s*Buy\s*:?\s*\(?\s*(\d+)\s*\)?\s*Sell\s*:?\s*\(?\s*(\d+)", text, re.I)
        if m:
            page_counts[key] = (int(m.group(2)), int(m.group(3)))
    if not mas and "ma" in page_counts:
        ma_buy, ma_sell = page_counts["ma"]
    if not indicators and "ind" in page_counts:
        ind_buy, ind_sell = page_counts["ind"]

    # The page lists a verdict per timeframe ("Daily" then e.g. "Strong Sell"); the Daily one is what we use.
    overall = None
    m = re.search(r"\bDaily\s+" + SIG, text, re.I) or re.search(r"(?:Summary|Overall)[:\s]*" + SIG, text, re.I)
    if m:
        overall = m.group(1)
    if not overall:
        el = soup.find(attrs={"class": re.compile(r"summary|verdict", re.I)})
        if el:
            mm = re.search(SIG, el.get_text(" ", strip=True), re.I)
            overall = mm.group(1) if mm else None
    overall = _norm_sig(overall).upper() if overall and _norm_sig(overall) in (
        "Strong Buy", "Buy", "Neutral", "Sell", "Strong Sell") else None

    if "RSI" not in indicators and not mas and not page_counts:
        raise ParseError("page has no recognisable technical indicators (layout changed, or not a technical page)")

    from .indicators import verdict_from_counts
    total_b, total_s = ma_buy + ind_buy, ma_sell + ind_sell
    derived = verdict_from_counts(total_b, total_s)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    h1 = soup.find("h1")
    tm = re.search(r"\(([A-Z0-9]{2,10})\)", (h1.get_text(" ", strip=True) if h1 else "") + " " + title)
    page_name = re.sub(r"\s*\([A-Z0-9]{2,10}\)\s*$", "", h1.get_text(" ", strip=True)) if h1 else ""
    return {
        "ticker": tm.group(1) if tm else None, "page_name": page_name,
        "verdict": overall or derived, "verdict_page": overall, "verdict_derived": derived,
        "rsi": indicators.get("RSI", {}).get("value"), "macd": indicators.get("MACD", {}).get("value"),
        "ma_buy": ma_buy, "ma_sell": ma_sell, "ind_buy": ind_buy, "ind_sell": ind_sell,
        "indicators": indicators, "mas": mas, "page_counts": page_counts,
        "text_has_symbol": text[:4000],
    }


def parse_news(html, limit=8):
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=re.compile(r"/news/")):
        title = a.get_text(" ", strip=True)
        href = a["href"]
        if len(title) < 25 or href in seen:
            continue
        seen.add(href)
        if href.startswith("/"):
            href = config.INVESTING_BASE + href
        dt = ""
        parent = a.find_parent(["article", "li", "div"])
        if parent:
            t = parent.find("time")
            dt = (t.get("datetime") or t.get_text(strip=True)) if t else ""
        out.append({"title": title, "url": href, "date": dt})
        if len(out) >= limit:
            break
    return out


SLUG_RE = re.compile(r"[a-z0-9\-_.]{2,80}")


def parse_components(html):
    """Index components page -> [(name, slug, last_price_or_None)] from table rows linking to /equities/<slug>.
    Only table rows are used: the page also has navigation links to /equities/... that must be ignored."""
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for tr in soup.find_all("tr"):
        a = tr.find("a", href=re.compile(r"/equities/[^/?#]+"))
        if not a:
            continue
        slug = re.sub(r"-(technical|news|historical-data)$", "", re.search(r"/equities/([^/?#]+)", a["href"]).group(1))
        name = a.get_text(" ", strip=True)
        if not name or slug in seen or not SLUG_RE.fullmatch(slug):      # an odd link must not break the matching of every other company
            continue
        price = None
        for td in tr.find_all("td"):
            t = td.get_text(strip=True).replace(",", "")
            if re.fullmatch(r"\d+(\.\d+)?", t):
                price = float(t)
                break
        seen.add(slug)
        out.append((name, slug, price))
    return out


def parse_last_price(html):
    soup = BeautifulSoup(html, "html.parser")
    el = soup.find(attrs={"data-test": "instrument-price-last"})
    pct = soup.find(attrs={"data-test": "instrument-price-change-percent"})
    if not el:
        return None
    return {"last": _val(el.get_text(strip=True)),
            "change_pct": _val(re.sub(r"[()%+]", "", pct.get_text(strip=True))) if pct else None}


# ---------------- fetch API ----------------
def technical_url(slug):
    return urls.build("inv_technical", slug=slug)


def fetch_technical(slug):
    return parse_technical(http_get(technical_url(slug)))


def fetch_news(slug):
    return parse_news(http_get(urls.build("inv_news", slug=slug)))


def fetch_index_value(source_id):
    try:
        return parse_last_price(http_get(urls.build(source_id)))
    except Exception:
        return None


# ---------------- symbol mapping ----------------
_STOP = {"limited", "ltd", "co", "company", "corporation", "corp", "pakistan", "pk", "the", "pvt", "plc", "of", "and"}


def _norm_name(s):
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s.replace("-", " "))
    return " ".join(w for w in s.split() if w not in _STOP)


def _token_overlap(a, b):
    """Share of the PSX name's words (3+ letters) that start like a word in the Investing.com name."""
    ta = [t for t in a.split() if len(t) >= 3]
    tb = b.split()
    if not ta or not tb:
        return 0.0
    return sum(1 for t in ta if any(u.startswith(t[:3]) for u in tb)) / len(ta)


def _names_match(psx_name, page_name, threshold=0.6):
    a, b = _norm_name(psx_name), _norm_name(page_name)
    if not a or not b:
        return False
    return _token_overlap(a, b) >= threshold and _token_overlap(b, a) >= threshold


def auto_map_all():
    """Match every index company to its Investing.com page (uses the cached components lists). Returns (mapped, unmatched)."""
    have = {r["symbol"] for r in db.rows("SELECT symbol FROM symbol_map")}
    todo = [r["symbol"] for r in db.rows(
        "SELECT symbol FROM companies WHERE in_kse100=1 OR in_kse30=1 OR in_kmi30=1 OR in_psxdiv20=1 OR in_kmiall=1 ORDER BY symbol")
        if r["symbol"] not in have]
    mapped, unmatched = 0, []
    for sym in todo:
        try:
            get_mapping(sym, retry=True, guess=False)
            mapped += 1
        except (NoMapping, ValueError):       # one company that cannot be matched must never stop the rest
            unmatched.append(sym)
    return mapped, unmatched


def _score_all(name, comps, price=None, exclude=()):
    """Score every Investing.com company against a PSX company. Returns [(score, slug, inv_name, inv_price)] best first.
    PSX names are abbreviated ("Oil & Gas Dev.Co"), so the last price is a strong second signal."""
    n = _norm_name(name)
    scored = []
    for item in comps:
        iname, slug = item[0], item[1]
        iprice = item[2] if len(item) > 2 else None
        if slug in exclude:
            continue
        cand = _norm_name(iname)
        r = difflib.SequenceMatcher(None, n, cand).ratio() if n and cand else 0.0
        if n and cand and (n in cand or cand in n):
            r = max(r, 0.8)
        r = max(r, _token_overlap(n, cand))
        exact = bool(n) and n == cand                  # the same company name: strong evidence on its own
        if exact:
            r = max(r, 1.3)
        if price and iprice:
            dev = abs(iprice / price - 1)
            if dev >= 0.05:
                if not exact:                          # the list price of thinly traded stocks is often stale, so it must never reject an exact name
                    r -= 0.5
            elif r >= 0.4:                     # price only helps when the names are at least loosely alike
                r += 0.6 if dev < 0.02 else 0.2
        scored.append((r, slug, iname, iprice))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


_SLUG_SUFFIX = {"limited", "ltd", "pvt", "private", "co", "company", "corporation", "corp", "plc", "inc"}
_SLUG_TRIM = {"mills", "mill", "industries", "industry", "pakistan"}


def guess_slugs(name):
    """Likely Investing.com page names for a company that is not in the index lists, e.g. "Din Textile Mills Ltd" ->
    ["din-textile-mills", "din-textile"]. They are only guesses: the page's company name is checked on the first fetch."""
    words = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " ")).split()
    while words and words[-1] in _SLUG_SUFFIX:
        words.pop()
    out = []
    for cut in (0, 1, 2):
        w = words[:len(words) - cut] if cut else list(words)
        if cut and (len(w) < 1 or words[len(w)] not in _SLUG_TRIM):      # only ever drop words like "Mills" / "Industries"
            break
        slug = "-".join(w)
        if len(slug) >= 3 and slug not in out and SLUG_RE.fullmatch(slug):
            out.append(slug)
    return out


def best_slug_for(name, comps, price=None, exclude=()):
    scored = _score_all(name, comps, price, exclude)
    if not scored or scored[0][0] < 0.8:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.1:
        return None  # ambiguous: make the user pick
    return scored[0][1]


def suggestions(symbol, n=6):
    """Ranked candidate Investing.com pages for one PSX symbol, for the 'Find' button."""
    symbol = safe_symbol(symbol)
    from . import psx_source
    name = psx_source.company_name(symbol) or symbol
    comp = db.row("SELECT price_p FROM companies WHERE symbol=?", (symbol,)) or {}
    price = (comp.get("price_p") or 0) / 100.0 or None
    out = []
    for r, slug, iname, iprice in _score_all(name, _components(), price)[:n]:
        out.append({"slug": slug, "name": iname, "price": iprice, "url": technical_url(slug),
                    "page_url": urls.build("inv_page", slug=slug), "score": round(max(0.0, min(r, 1.6)) / 1.6 * 100)})
    return {"symbol": symbol, "name": name, "price": price, "candidates": out}


def _components(force=False):
    pairs, fetched = xmlstore.load_pairs("investing_components")
    if pairs and not force and fetched and parse_iso(fetched) and (now_pkt() - parse_iso(fetched)).total_seconds() < 7 * 86400:
        return [(a, b.split("|")[0], float(b.split("|")[1]) if "|" in b and b.split("|")[1] else None) for a, b in pairs
                if SLUG_RE.fullmatch(b.split("|")[0])]
    allc = []
    for src_id in ("inv_components_1", "inv_components_2"):
        try:
            allc += parse_components(http_get(urls.build(src_id)))
        except (Blocked, FetchError):
            raise
        except Exception:
            continue
    uniq = {}
    for name, slug, price in allc:
        uniq.setdefault(slug, (name, slug, price))
    allc = list(uniq.values())
    if allc:
        xmlstore.save_pairs("investing_components", [(n, f"{sl}|{'' if p is None else p}") for n, sl, p in allc])
    return allc


MISS_HOURS = 24


def no_page_known(symbol):
    """True when automatic matching failed for this symbol recently (so it is not retried, and not logged, on every scan)."""
    t = parse_iso(db.get_kv("map_miss:" + symbol))
    return bool(t) and (now_pkt() - t).total_seconds() < MISS_HOURS * 3600 and not db.row("SELECT 1 FROM symbol_map WHERE symbol=?", (symbol,))


def get_mapping(symbol, resolve=True, retry=False, guess=True):
    """Return slug for a PSX symbol, resolving+caching it on first use. Raises NoMapping.
    A failed match is remembered for a day; retry=True ignores that memory."""
    symbol = safe_symbol(symbol)
    r = db.row("SELECT * FROM symbol_map WHERE symbol=?", (symbol,))
    if r:
        return r
    if resolve and not retry and no_page_known(symbol):
        e = NoMapping(f"{symbol}: no matching Investing.com page was found (it is probably not in the Investing.com index lists); "
                      "set it in Autopilot & WAHA > Symbol map if you know the page")
        e.repeat = True
        raise e
    known = symbol_catalog.get(symbol)
    if known and known["slug"] not in (db.get_kv("map_rejected:" + symbol, []) or []):   # written down before: no guessing needed
        set_mapping(symbol, known["slug"], verified=0, manual=0, remember=False)
        return db.row("SELECT * FROM symbol_map WHERE symbol=?", (symbol,))
    if not resolve:
        raise NoMapping(symbol)
    from . import psx_source
    name = psx_source.company_name(symbol)
    comp = db.row("SELECT price_p FROM companies WHERE symbol=?", (symbol,)) or {}
    price = (comp.get("price_p") or 0) / 100.0 or None
    rejected = set(db.get_kv("map_rejected:" + symbol, []) or [])
    slug = best_slug_for(name, _components(), price, rejected)
    if not slug and name and guess:                                                    # not in the index lists: try the page name the company would have
        slug = next((g for g in guess_slugs(name) if g not in rejected), None)
    if not slug:
        db.set_kv("map_miss:" + symbol, iso())
        raise NoMapping(f"{symbol}: could not auto-match an Investing.com page; set it in Autopilot & WAHA > Symbol map")
    set_mapping(symbol, slug, verified=0, manual=0)
    return db.row("SELECT * FROM symbol_map WHERE symbol=?", (symbol,))


def set_mapping(symbol, slug, verified=0, manual=0, remember=True):
    symbol = safe_symbol(symbol)
    slug = slug.strip().strip("/")
    slug = re.sub(r"^https?://[^/]+/equities/", "", slug)
    slug = re.sub(r"-technical$|-news$", "", slug)
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("Slug must look like 'oil---gas-dev'")
    db.set_kv("map_miss:" + symbol, None)
    if manual and remember:
        symbol_catalog.remember(symbol, slug, source="manual")
    with db.tx() as c:
        c.execute("INSERT INTO symbol_map(symbol,slug,verified,manual,updated) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(symbol) DO UPDATE SET slug=excluded.slug, verified=excluded.verified, "
                  "manual=excluded.manual, updated=excluded.updated", (symbol, slug, verified, manual, iso()))


def mark_verified(symbol, ok):
    with db.tx() as c:
        c.execute("UPDATE symbol_map SET verified=? WHERE symbol=?", (1 if ok else 0, symbol))


# ---------------- high-level helpers used by signals/autopilot ----------------
def _reject_slug(symbol, slug):
    rej = set(db.get_kv("map_rejected:" + symbol, []) or [])
    rej.add(slug)
    db.set_kv("map_rejected:" + symbol, sorted(rej))
    with db.tx() as c:
        c.execute("DELETE FROM symbol_map WHERE symbol=?", (symbol,))


def technical_for(symbol):
    """Fetch+parse the technical page for a PSX symbol. Verifies the ticker on the page."""
    if config.demo_mode():
        raise NoMapping("demo mode has no Investing.com")
    m = get_mapping(symbol)
    try:
        parsed = fetch_technical(m["slug"])
    except FetchError as e:
        if "HTTP 404" in str(e) and not m["manual"] and not m["verified"] and not symbol_catalog.get(symbol):
            _reject_slug(symbol, m["slug"])                                  # a guessed page that does not exist: do not keep it
        raise
    tk = parsed.get("ticker")
    # Investing.com tickers often differ from PSX symbols (EFERT is "ENGR" there), so the company name decides.
    from . import psx_source
    psx_name = psx_source.company_name(symbol) or ""
    name_ok = bool(psx_name) and _names_match(psx_name, parsed.get("page_name"))
    no_ticker_wrong_name = (not tk) and bool(parsed.get("page_name")) and not name_ok and not m["manual"]   # a guessed page of another company
    if (tk and tk != symbol and not name_ok) or no_ticker_wrong_name:
        if not m["manual"]:
            _reject_slug(symbol, m["slug"])
        else:
            mark_verified(symbol, False)
        raise ParseError(f"Mapping mismatch: the page is '{parsed.get('page_name')}' ({tk}), which does not look like {symbol}"
                         f" ({psx_name or 'name unknown'}). Fix it in the URL Manager.")
    if tk == symbol or name_ok or re.search(rf"\b{re.escape(symbol)}\b", parsed.get("text_has_symbol", "")):
        mark_verified(symbol, True)
        symbol_catalog.remember(symbol, m["slug"], ticker=tk, name=parsed.get("page_name"), source="manual" if m["manual"] else "verified")
    parsed.pop("text_has_symbol", None)
    return parsed


def news_for(symbol):
    if config.demo_mode():
        return demo.news(symbol)
    m = get_mapping(symbol)
    items = fetch_news(m["slug"])
    if items:
        xmlstore.save_news(symbol, items)
    return items
