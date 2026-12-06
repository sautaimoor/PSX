"""Every external URL the app uses, in one place. Defaults can be overridden from the URL Manager page.

Overrides are validated: https only, host allow-list (so the server can never be pointed at an internal address),
and the required {placeholders} must be kept.
"""
import re
from urllib.parse import urlparse
from . import db

ALLOWED_HOSTS = {"dps.psx.com.pk", "www.investing.com", "investing.com"}
_P, _I = "https://dps.psx.com.pk", "https://www.investing.com"

SOURCES = [
    dict(id="psx_index", group="PSX (official)", label="Index constituents page",
         default=_P + "/indices/{code}", ph=["code"], sample={"code": "KSE100"},
         used="Company discovery, index membership (KSE100, KSE30, KMI30, PSXDIV20, KMIALLSHR), live prices"),
    dict(id="psx_screener", group="PSX (official)", label="All listed companies (screener)",
         default=_P + "/screener", ph=[], sample={}, used="Only when Settings > Universe = whole market"),
    dict(id="psx_summary", group="PSX (official)", label="Daily closing price file (history)",
         default=_P + "/download/mkt_summary/{date}.Z", ph=["date"], sample={"date": "<latest trading day>"},
         used="Price history, volatility, risk tiers, company names"),
    dict(id="psx_eod", group="PSX (official)", label="Daily history of one stock (EOD time series)",
         default=_P + "/timeseries/eod/{symbol}", ph=["symbol"], sample={"symbol": "OGDC"},
         used="History backfill: one request gives a stock's whole daily history, so Score Lab and Asad can test it straight away"),
    dict(id="psx_home", group="PSX (official)", label="Data portal home page (all index levels)",
         default=_P + "/", ph=[], sample={},
         used="The index cards: KSE-100, KSE-30, KMI-30, KSE All Share, KMI All Shares and PSX Div 20 (level, change, time) in one request"),
    dict(id="psx_int", group="PSX (official)", label="Intraday time series of a stock or index",
         default=_P + "/timeseries/int/{symbol}", ph=["symbol"], sample={"symbol": "OGDC"},
         used="Fallback for an index card when the home page cannot be read"),
    dict(id="psx_company", group="PSX (official)", label="Company page",
         default=_P + "/company/{symbol}", ph=["symbol"], sample={"symbol": "OGDC"}, used="Day range and 52-week range (limit helper), fallback for company names"),
    dict(id="inv_technical", group="Investing.com", label="Stock technical page",
         default=_I + "/equities/{slug}-technical", ph=["slug"], sample={"slug": "oil---gas-dev"},
         used="Verdict, RSI(14), MACD, moving-average tally"),
    dict(id="inv_page", group="Investing.com", label="Stock overview page (link only)",
         default=_I + "/equities/{slug}", ph=["slug"], sample={"slug": "engro-fertilizers-ltd"}, used="Link shown when suggesting a page; day / 52-week range if the PSX page has none"),
    dict(id="inv_news", group="Investing.com", label="Stock news page",
         default=_I + "/equities/{slug}-news", ph=["slug"], sample={"slug": "oil---gas-dev"}, used="Headlines for held stocks"),
    dict(id="inv_components_1", group="Investing.com", label="KSE-100 components list",
         default=_I + "/indices/karachi-100-components", ph=[], sample={}, used="Auto-matching PSX symbols to Investing.com pages"),
    dict(id="inv_components_2", group="Investing.com", label="All-share components list",
         default=_I + "/indices/karachi-all-share-components", ph=[], sample={}, used="Auto-matching (second list)"),
    dict(id="inv_idx_kse100", group="Investing.com", label="Karachi 100 (KSE-100)",
         default=_I + "/indices/karachi-100", ph=[], sample={}, used="Index level in the top strip"),
    dict(id="inv_idx_kse30", group="Investing.com", label="Karachi 30 (KSE-30)",
         default=_I + "/indices/karachi-30", ph=[], sample={}, used="Index level in the top strip"),
    dict(id="inv_idx_kmi30", group="Investing.com", label="Karachi Meezan 30 (KMI-30)",
         default=_I + "/indices/karachi-meezan-30", ph=[], sample={}, used="Index level in the top strip"),
    dict(id="inv_idx_ksi", group="Investing.com", label="Karachi All Share (KSI)",
         default=_I + "/indices/karachi-all-share", ph=[], sample={}, used="Index level in the top strip"),
    dict(id="inv_idx_kmiall", group="Investing.com", label="KMI All Shares",
         default=_I + "/indices/kmi-all-shares", ph=[], sample={}, used="Index level in the top strip"),
    dict(id="inv_idx_overview", group="Investing.com", label="Pakistan indices overview",
         default=_I + "/indices/pakistan-indices?include-major-indices=true&include-additional-indices=true&include-primary-sectors=true",
         ph=[], sample={}, used="Link only (reference)"),
]
BY_ID = {s["id"]: s for s in SOURCES}


def override_map():
    return db.get_setting("url_overrides") or {}


def template(src_id):
    return override_map().get(src_id) or BY_ID[src_id]["default"]


def build(src_id, **kw):
    return template(src_id).format(**kw)


def validate(src_id, url):
    """Return the cleaned URL or raise ValueError with a clear message."""
    if src_id not in BY_ID:
        raise ValueError("Unknown URL id")
    url = (url or "").strip()
    if not url or len(url) > 400 or re.search(r"\s", url):
        raise ValueError("Enter a single URL without spaces")
    u = urlparse(url.replace("{", "x").replace("}", "x"))
    if u.scheme != "https":
        raise ValueError("Only https:// URLs are allowed")
    if (u.hostname or "") not in ALLOWED_HOSTS:
        raise ValueError("Host not allowed. Allowed: " + ", ".join(sorted(ALLOWED_HOSTS)))
    need = set(BY_ID[src_id]["ph"])
    have = set(re.findall(r"\{(\w+)\}", url))
    if have != need:
        want = ", ".join("{%s}" % p for p in sorted(need)) or "no placeholders"
        raise ValueError(f"This URL must contain {want} exactly (found: {', '.join(sorted(have)) or 'none'})")
    try:
        url.format(**{p: "x" for p in need})
    except (KeyError, IndexError, ValueError):
        raise ValueError("Invalid placeholder syntax; use {name} only")
    return url


def set_override(src_id, url):
    url = validate(src_id, url)
    m = dict(override_map())
    if url == BY_ID[src_id]["default"]:
        m.pop(src_id, None)
    else:
        m[src_id] = url
    db.set_setting("url_overrides", m)
    return url


def reset(src_id):
    m = dict(override_map())
    m.pop(src_id, None)
    db.set_setting("url_overrides", m)


def check_host(url):
    if (urlparse(url).hostname or "") not in ALLOWED_HOSTS:
        raise ValueError(f"Blocked request to non-allowed host: {url[:80]}")


def listing():
    ov = override_map()
    out = []
    for s in SOURCES:
        out.append({"id": s["id"], "group": s["group"], "label": s["label"], "used": s["used"],
                    "url": ov.get(s["id"]) or s["default"], "default": s["default"], "overridden": s["id"] in ov,
                    "placeholders": s["ph"], "check": db.get_kv("urlcheck:" + s["id"])})
    return out
