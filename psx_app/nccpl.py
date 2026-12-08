"""NCCPL market information (https://www.nccpl.com.pk/market-information). One page holds every table; this module saves the ones the app
can use, once per trading day, and reads them back. Read-only data for the Score Lab and the risk checks; nothing here trades.

What is saved: VaR margin and haircut per stock (futures are left out), the foreign (FIPI) and local (LIPI) investor flows by client type,
by sector and as a summary, the margin financing (MFS) open position per stock, and the share of each stock's trading that settled in
investors' own accounts (UIN settlement). Debt, bonds and government securities are kept out of the stock tables.

The date of every table is read from the page itself (the VaR date column and the date boxes), never taken from the clock.

The page is downloaded with Scrapling by default (http mode, or browser mode if the tables are filled in by JavaScript); the built-in
download is the other choice. Everything is polite: 2 to 4 seconds between requests, and a 403/429/503 or a challenge page pauses every
NCCPL request for 30 minutes. It never tries to get around a challenge. The raw page of each fetch is saved in data/nccpl_raw.
"""
import logging
import random
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET
from bs4 import BeautifulSoup
from . import config, db, urls
from .util import iso, now_pkt, parse_iso

log = logging.getLogger("psx.nccpl")

PAGES = {"market": "https://www.nccpl.com.pk/market-information"}
HOSTS = ("www.nccpl.com.pk", "nccpl.com.pk")
ENGINES = ("scrapling", "builtin")
MODES = ("http", "browser")
PAUSE_MIN = 30
KEEP_RAW = 3                       # dated copies kept per page; the newest is always also saved as <page>.html
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

_lock = threading.Lock()
_net_lock = threading.Lock()
_last_request = [0.0]
_state = {"running": False, "message": "", "done": 0, "total": 0}


class Blocked(Exception):
    pass


class FetchError(Exception):
    pass


# ---------------- downloading ----------------
def settings():
    return db.get_setting("nccpl_engine") or "scrapling", db.get_setting("nccpl_mode") or "http"


def set_engine(engine, mode):
    if engine not in ENGINES:
        raise ValueError("Engine must be scrapling or builtin")
    if mode not in MODES:
        raise ValueError("Mode must be http or browser")
    if engine == "scrapling":
        from . import investing_scrapling as sc
        ok, why = sc.available(mode)
        if not ok:
            raise ValueError(why)
    db.set_setting("nccpl_engine", engine)
    db.set_setting("nccpl_mode", mode)
    db.log_event(0, "user", f"NCCPL engine set to {engine}" + (f" ({mode})" if engine == "scrapling" else ""))
    return status()


def page_url(name):
    over = db.get_setting("nccpl_urls") or {}
    return over.get(name) or PAGES[name]


def check_host(url):
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme != "https" or (u.hostname or "") not in HOSTS:
        raise ValueError(f"Blocked request to a non-NCCPL address: {url[:80]}")


def blocked_until():
    t = parse_iso(db.get_kv("nccpl_blocked_until", None) or "")
    if t and t.tzinfo is None:
        t = t.replace(tzinfo=config.TZ)
    return t


def is_blocked():
    t = blocked_until()
    return bool(t and t > now_pkt())


def _set_blocked(why):
    db.set_kv("nccpl_blocked_until", iso(now_pkt() + timedelta(minutes=PAUSE_MIN)))
    db.set_kv("nccpl_block_reason", why)


def _download(url, engine=None, mode=None):
    """One download by the chosen engine. Returns (status, text)."""
    saved_engine, saved_mode = settings()
    engine, mode = engine or saved_engine, mode or saved_mode
    if engine == "scrapling":
        from . import investing_scrapling
        return investing_scrapling.fetch(url, mode)
    try:
        from curl_cffi import requests as cr
        r = cr.get(url, impersonate="chrome", timeout=30, headers={"Accept-Language": "en-US,en;q=0.9"})
    except ImportError:
        import requests
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=30)
    return r.status_code, r.text


def http_get(url, engine=None, mode=None):
    check_host(url)
    if is_blocked():
        raise Blocked(f"NCCPL requests are paused until {iso(blocked_until())} ({db.get_kv('nccpl_block_reason', '')})")
    with _net_lock:
        wait = _last_request[0] + random.uniform(2.0, 4.0) - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            status, text = _download(url, engine, mode)
        except Exception as e:
            raise FetchError(f"{url}: {e}")
        finally:
            _last_request[0] = time.time()
    if status in (403, 429, 503):
        _set_blocked(f"HTTP {status}")
        raise Blocked(f"HTTP {status} from NCCPL")
    if status != 200:
        raise FetchError(f"{url}: HTTP {status}")
    if "Just a moment" in text[:3000] or "cf-chl" in text[:5000]:
        _set_blocked("challenge page")
        raise Blocked("NCCPL showed a challenge page")
    return text


# ---------------- reading the tables ----------------
NUM_RE = re.compile(r"^\(?-?[\d,]*\.?\d+\)?$")
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
SYM_RE = re.compile(r"[A-Z0-9][A-Z0-9\-]{0,19}")
DEBT_RE = re.compile(r"^P\d{2}[A-Z]{3}")           # government debt securities such as P01GHS020927: not stocks
TOTALS = ("TOTAL", "GRAND-TOTAL", "GRAND TOTAL")
EQUITY_MARKETS = ("REG", "NDM", "GEM")             # cash-market codes; FUT (futures) and BNB (bonds) are separated from cash stock flows
SECTOR_MARKETS = ("REG", "FUT", "NDM", "GEM", "BNB")
DEBT_SECTOR = "S0036"

# Client group classification (4 actionable groups replacing crude Foreign vs Local mirror)
FOREIGN_SMART = ("FOREIGN CORPORATES", "FOREIGN INDIVIDUAL", "OVERSEAS PAKISTANI")
LOCAL_INSTITUTIONS = ("MUTUAL FUNDS", "BANKS / DFI", "INSURANCE COMPANIES", "NBFC", "COMPANIES", "OTHER ORGANIZATION")
BROKER_PROP = ("BROKER PROPRIETARY TRADING",)
RETAIL = ("INDIVIDUALS",)
INSTITUTIONS = ("MUTUAL FUNDS", "FOREIGN CORPORATES", "BANKS / DFI", "INSURANCE COMPANIES")
SMART_INSTITUTIONS = FOREIGN_SMART + LOCAL_INSTITUTIONS

CLIENT_GROUP_MAP = {
    **{c: "foreign_smart" for c in FOREIGN_SMART},
    **{c: "local_inst" for c in LOCAL_INSTITUTIONS},
    **{c: "broker_prop" for c in BROKER_PROP},
    **{c: "retail" for c in RETAIL},
}
FUT_CROWDING_MIN_PKR = 1_000_000.0                 # Individuals FUT net buy threshold while institutions sell REG
FUT_ALIGN_MIN_PKR = 1_000_000.0                    # Broker prop + Overseas FUT net buy threshold confirming REG institutional inflow


def client_group_of(client):
    """'foreign_smart' | 'local_inst' | 'broker_prop' | 'retail' | '' for a client type string."""
    return CLIENT_GROUP_MAP.get((client or "").strip().upper(), "")


def implied_price(val, vol):
    """Implied execution price (PKR/share) = abs(value) / abs(volume), or None when volume is zero/missing."""
    if val is None or vol is None:
        return None
    v = abs(float(vol))
    if v <= 0:
        return None
    return round(abs(float(val)) / v, 2)

# where each table lives on the page: (kind, [ids of the table or of the pane around it])
TABLES = [
    ("var", ["tab-var-margins-4"]),
    ("fipi", ["fipi-normal"]),
    ("fipi_sector", ["fipiSectorDataTable", "fipi-sector-wise"]),
    ("lipi", ["lipiNormalDataTable", "lipi-normal"]),
    ("lipi_sector", ["lipiSectorDataTable", "lipi-sector-wise"]),
    ("fipi_sum", ["fipiTable"]),
    ("lipi_sum", ["lipiDataTable"]),
    ("mfs", ["mfs-open-position"]),
    ("settle", ["sett-info-uin-wise"]),
]
FLOW_KINDS = ("fipi", "fipi_sector", "lipi", "lipi_sector", "fipi_sum", "lipi_sum")


def num(s):
    """'1,104,132' -> 1104132.0, '(67,398)' -> -67398.0, '' or '-' -> None."""
    t = (s or "").strip().replace(",", "").replace(" ", "")
    if not t or t in ("-", "--", "---", "N/A", "n/a"):
        return None
    if not NUM_RE.match(t):
        return None
    neg = t.startswith("(") and t.endswith(")")
    try:
        v = float(t.strip("()"))
    except ValueError:
        return None
    return -abs(v) if neg else v


def to_date(s):
    """'23-NOV-26', '23-Nov-2026', '23/11/2026', '2026-11-23' -> '2026-11-23'. None when it is not a date."""
    t = (s or "").strip()
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m:
        return _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"\b(\d{1,2})[-/ ]([A-Za-z]{3})[A-Za-z]*[-/ ,]+(\d{2,4})\b", t)
    if m and m.group(2).upper() in MONTHS:
        y = int(m.group(3))
        return _valid(y + 2000 if y < 100 else y, MONTHS[m.group(2).upper()], int(m.group(1)))
    m = re.search(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b", t)
    if m:
        return _valid(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def _valid(y, m, d):
    try:
        return datetime(y, m, d).date().isoformat()
    except ValueError:
        return None


def _norm(h):
    return re.sub(r"[^a-z0-9%]+", " ", (h or "").lower()).strip()


def _col(headers, *names):
    for n in names:
        if n in headers:
            return headers.index(n)
    return None


def table_rows(tbl):
    """(header rows, body rows) of one <table>: header rows are the ones in <thead> or made only of <th>; a table with no header gets none."""
    heads, body = [], []
    for tr in tbl.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if not any(cells):
            continue
        if tr.find_parent("thead") or (tr.find("th") and not tr.find("td")):
            heads.append(cells)
        else:
            body.append(cells)
    return heads, body


def find_table(soup, ids):
    """The <table> whose id is one of ids, or the biggest table inside the element with that id."""
    for i in ids:
        el = soup.find(id=i)
        if el is None:
            continue
        cands = [el] if el.name == "table" else el.find_all("table")
        best = None
        for t in cands:
            h, b = table_rows(t)
            if best is None or len(b) > best[1]:
                best = (t, len(b), h, b)
        if best and best[1]:
            return best[0], best[2], best[3]
    return None


def _date_boxes(el):
    """Dates held by the date boxes (<input>) next to a table. When it is a range the last one is the day we want."""
    out = []
    for inp in el.find_all("input"):
        d = to_date(inp.get("value") or "")
        if d:
            out.append(d)
    return out[-1] if out else None


def pane_date(tbl, ancestors):
    """The date shown in the date box of the pane around this table: walk up while the parent holds no other known table."""
    mine = ancestors[id(tbl)]
    others = set()
    for k, v in ancestors.items():
        if k != id(tbl):
            others |= v
    best = None
    for node in tbl.parents:
        if id(node) in others:                              # this level already holds another table: it is not just our pane
            break
        d = _date_boxes(node)
        if d:
            best = d
    return best


def parse_var(heads, body):
    h = _norm_head(heads)
    ix = {"date": _col(h, "date"), "symbol": _col(h, "symbol"), "var_value": _col(h, "var value", "var"), "haircut": _col(h, "hair cut", "haircut"),
          "avg26": _col(h, "26week avg", "26 week avg", "26week average"), "acc_qty": _col(h, "acc qty%", "acc qty %", "acc qty"),
          "half_hour": _col(h, "half hour avg rate", "half hourly avg rate", "half hour avg", "half hourly avg"), "free_float": _col(h, "free float")}
    out, futures = [], 0
    for r in body:
        get = lambda k: r[ix[k]] if ix[k] is not None and ix[k] < len(r) else ""
        sym = get("symbol").strip().upper()
        d = to_date(get("date"))
        if not sym or not d or not SYM_RE.fullmatch(sym):
            continue
        if "-" in sym:                                     # KEL-DEC, KSE30-FEB ...: futures contracts, not stocks
            futures += 1
            continue
        out.append({"date": d, "symbol": sym, "var_value": num(get("var_value")), "haircut": num(get("haircut")), "avg26": num(get("avg26")),
                    "acc_qty": num(get("acc_qty")), "half_hour": num(get("half_hour")), "free_float": num(get("free_float"))})
    return out, futures


def _norm_head(heads):
    """The header row with the most cells, normalised (a table may have a title row above the real header)."""
    if not heads:
        return []
    return [_norm(x) for x in max(heads, key=len)]


def parse_flows(kind, heads, body, date):
    """FIPI/LIPI rows. A blank client cell under a TOTAL row is that client's total; a GRAND-TOTAL row belongs to 'ALL'."""
    h = _norm_head(heads)
    out = []
    if kind.endswith("_sum"):
        ix = {"client": _col(h, "client type"), "market": _col(h, "segment"), "buy_val": _col(h, "gross buy pkr", "gross buy"),
              "sell_val": _col(h, "gross sell pkr", "gross sell"), "net_val": _col(h, "net buy sell pkr", "net buy sell"), "usd": _col(h, "net buy sell usd")}
    else:
        ix = {"client": _col(h, "client type"), "sec_code": _col(h, "sec code"), "sector": _col(h, "sector name"), "market": _col(h, "market type"),
              "buy_vol": _col(h, "buy volume"), "buy_val": _col(h, "buy value pkr", "buy value"), "sell_vol": _col(h, "sell volume"),
              "sell_val": _col(h, "sell value pkr", "sell value"), "net_vol": _col(h, "net volume"), "net_val": _col(h, "net value pkr", "net value"), "usd": _col(h, "usd")}
    if ix["client"] is None or ix["market"] is None:
        return out
    client = ""
    last_market = ""
    for r in body:
        get = lambda k: r[ix[k]].strip() if ix.get(k) is not None and ix[k] < len(r) else ""
        market = get("market").upper().replace("GRAND TOTAL", "GRAND-TOTAL")
        if not market:
            continue
        cell = get("client").upper()
        before, last_market = last_market, market
        if kind.endswith("_sum") and market == "TOTAL" and not cell and before == "DEBT":
            continue                                       # the total under the debt rows: debt is not part of this app's equity figures
        if cell:
            client = cell                                  # a blank client cell means "same client as the row above"
        if kind.endswith("_sector"):
            if market in TOTALS or market not in SECTOR_MARKETS:
                continue                                   # keep ALL 5 actionable market types (REG, FUT, NDM, GEM, BNB); skip TOTAL / GRAND-TOTAL summary rows
        # GRAND-TOTAL is everybody; in a summary table the TOTAL row is everybody too, while in the by-client tables it is that client's subtotal
        row_client = "ALL" if market == "GRAND-TOTAL" or (kind.endswith("_sum") and market == "TOTAL") else client
        if not row_client:
            continue
        sec = get("sec_code")
        bv, bval = num(get("buy_vol")), num(get("buy_val"))
        sv, sval = num(get("sell_vol")), num(get("sell_val"))
        nv, nval, usd = num(get("net_vol")), num(get("net_val")), num(get("usd"))
        row = {"date": date, "kind": kind, "client": row_client, "sec_code": "" if sec.strip("-") == "" else sec, "sector": get("sector") if get("sector").strip("-") else "",
               "market": market, "buy_vol": bv, "buy_val": bval, "sell_vol": sv, "sell_val": sval,
               "net_vol": nv, "net_val": nval, "usd": usd,
               "client_group": client_group_of(row_client),
               "implied_buy_px": implied_price(bval, bv),
               "implied_sell_px": implied_price(sval, sv)}
        if row["buy_val"] is None and row["sell_val"] is None and row["net_val"] is None:
            continue
        out.append(row)
    return out


def parse_mfs(body, date):
    """Margin financing open position: positions are fixed (the header has two lines): 2-3 open, 4-5 release, 6-7 take-up, 8 markup,
    9-11 net open (volume, value, % ), 12 free float, 13 % of the free float that is financed."""
    out = []
    for r in body:
        if len(r) < 14:
            continue
        sym = r[0].strip().upper()
        if not SYM_RE.fullmatch(sym) or DEBT_RE.match(sym) or sym in ("VOLUME", "SYMBOL"):
            continue
        n = [num(x) for x in r[2:14]]
        out.append({"date": date, "symbol": sym, "name": r[1].strip(), "open_vol": n[0], "open_val": n[1], "release_vol": n[2], "release_val": n[3],
                    "takeup_vol": n[4], "takeup_val": n[5], "markup": n[6], "net_vol": n[7], "net_val": n[8], "net_pct": n[9], "free_float": n[10],
                    "pct_financed": n[11]})
    return out


def parse_settle(heads, body, date):
    h = _norm_head(heads)
    ix = {"symbol": _col(h, "symbol"), "name": _col(h, "name"), "trade_vol": _col(h, "trade volume"), "trade_val": _col(h, "trade value"),
          "uin_vol": _col(h, "uin settlement volume"), "uin_val": _col(h, "uin settlement value"), "pct_vol": _col(h, "uin percentage volume"),
          "pct_val": _col(h, "uin percentage value")}
    if ix["symbol"] is None or ix["uin_val"] is None:
        return []
    out = []
    for r in body:
        get = lambda k: r[ix[k]] if ix[k] is not None and ix[k] < len(r) else ""
        sym = get("symbol").strip().upper()
        if not SYM_RE.fullmatch(sym) or DEBT_RE.match(sym):
            continue
        out.append({"date": date, "symbol": sym, "name": get("name").strip(), "trade_vol": num(get("trade_vol")), "trade_val": num(get("trade_val")),
                    "uin_vol": num(get("uin_vol")), "uin_val": num(get("uin_val")), "pct_vol": num(get("pct_vol")), "pct_val": num(get("pct_val"))})
    return out


def parse_page(html):
    """Everything the page holds that we keep: {'date', 'var', 'flows', 'mfs', 'settle', 'tables': {kind: rows read}, 'notes': [...], 'futures': n}."""
    soup = BeautifulSoup(html or "", "html.parser")
    found = {}
    for kind, ids in TABLES:
        t = find_table(soup, ids)
        if t:
            found[kind] = t
    out = {"date": None, "var": [], "flows": [], "mfs": [], "settle": [], "tables": {}, "notes": [], "futures": 0}
    if "var" in found:
        out["var"], out["futures"] = parse_var(found["var"][1], found["var"][2])
        out["tables"]["var"] = len(out["var"])
        dates = sorted({r["date"] for r in out["var"]})
        out["date"] = dates[-1] if dates else None
    ancestors = {id(v[0]): {id(p) for p in v[0].parents} for v in found.values()}
    for kind, (tbl, heads, body) in found.items():
        if kind == "var":
            continue
        d = pane_date(tbl, ancestors) or out["date"]
        if d and out["date"] and d > out["date"]:           # a date box set to "today" while the table still shows the last trading day
            out["notes"].append(f"{kind}: its date box says {d}, newer than the VaR date {out['date']}; saved under {out['date']}")
            d = out["date"]
        if not d:
            out["notes"].append(f"{kind}: no date found on the page, skipped")
            continue
        if kind in FLOW_KINDS:
            rows = parse_flows(kind, heads, body, d)
            out["flows"] += rows
        elif kind == "mfs":
            rows = parse_mfs(body, d)
            out["mfs"] = rows
        else:
            rows = parse_settle(heads, body, d)
            out["settle"] = rows
        out["tables"][kind] = len(rows)
        if out["date"] and d != out["date"]:
            out["notes"].append(f"{kind} shows {d} while the VaR table shows {out['date']}")
    if not out["date"]:
        ds = sorted({r["date"] for r in out["flows"] + out["mfs"] + out["settle"]})
        out["date"] = ds[-1] if ds else None
    return out


# ---------------- the XML a separate scheduler drops into the inbox folder ----------------
XML_TABS = [("fipi sector", "fipi_sector"), ("lipi sector", "lipi_sector"), ("fipi normal", "fipi"), ("lipi normal", "lipi"),
            ("fipi", "fipi_sum"), ("lipi", "lipi_sum"), ("var", "var"), ("mfs", "mfs"), ("uin", "settle"), ("settlement", "settle")]
MAX_XML = 20 * 1024 * 1024
INBOX_NOTE = """NCCPL inbox
===========
Drop the daily NCCPL XML file here. The name must look like NCCPL_FIPI_LIPI_20261206.xml (NCCPL_FIPI_LIPI_, then the date as YYYYMMDD, anything after it, .xml).

- The PSX Smart Advisor app looks in this folder when it starts, every morning at 08:45 (Pakistan time),
  and when you press "Scan folder now". By default, scheduled morning runs pick the latest matching XML file.
- A file is read once it has not changed for 10 seconds. A file that does not match the name above is ignored.
- Your files are never moved, renamed or deleted.
- All actionable market types (REG, FUT, NDM, GEM, BNB) of the FIPI and LIPI sector tables are stored; TOTAL / GRAND-TOTAL summary rows are skipped, and BNB (debt/bonds) is strictly isolated from equity sector scores.
- The trade date is taken from inside the file, not from the file name. Reading the same trade date again replaces it, so nothing is doubled.
"""
FILE_RE = re.compile(r"^NCCPL_FIPI_LIPI_(20\d\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[^/\\]*\.xml$", re.I)
SCAN_TIMES_DEFAULT = "08:45"
MAX_BACKLOG = 10                   # at most this many of the newest matching files are looked at in one scan
INBOX_QUIET_SECONDS = 10           # a file is read only when it has not been touched for this long (the other program may still be writing it)


def _tab_kind(name):
    n = " " + _norm(name) + " "
    for key, kind in XML_TABS:
        if n.strip() == key or f" {key} " in n or (len(key) > 4 and key in n):
            return kind
    return None


def _tab_date(filters):
    """The day a tab shows, from its date boxes (Filters). A range must be a single day; otherwise None."""
    days = {to_date(v) for k, v in filters.items() if "date" in k.lower() and to_date(v)}
    return days.pop() if len(days) == 1 else None


def parse_xml(text):
    """Read the XML the scraper writes: <NCCPL><Tab name=..><Filters .../><Headers/><Rows/></Tab>...</NCCPL>. Same result shape as parse_page.
    The day of every tab comes from the tab's own date boxes, never from the file name or the clock."""
    if re.search(r"<!(DOCTYPE|ENTITY)", text or "", re.I):
        raise ValueError("That XML file uses features this reader does not accept (DOCTYPE or ENTITY)")
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError as e:
        raise ValueError(f"That is not a readable XML file ({e})")
    if root.tag != "NCCPL":
        raise ValueError("That XML file is not an NCCPL file (the first element should be <NCCPL>)")
    out = {"date": None, "var": [], "flows": [], "mfs": [], "settle": [], "tables": {}, "notes": [], "futures": 0, "scraped_at": root.get("scrapedAt")}
    dates = []
    for tab in root.findall("Tab"):
        name = tab.get("name") or ""
        kind = _tab_kind(name)
        if kind is None:
            out["notes"].append(f"tab '{name}' is not one this app uses, skipped")
            continue
        heads = [[(h.text or "").strip() for h in tab.findall("Headers/Header")]]
        body = [[(c.text or "").strip() for c in row.findall("Cell")] for row in tab.findall("Rows/Row")]
        if not body:
            out["notes"].append(f"tab '{name}' has no rows")
            continue
        if kind == "var":
            rows, fut = parse_var(heads, body)
            out["var"] += rows
            out["futures"] += fut
            out["tables"][kind] = len(rows)
            dates += [r["date"] for r in rows]
            continue
        d = _tab_date(dict(tab.find("Filters").attrib) if tab.find("Filters") is not None else {})
        if not d:
            out["notes"].append(f"tab '{name}': no single day in its date boxes, skipped")
            continue
        if d > now_pkt().date().isoformat():
            out["notes"].append(f"tab '{name}': its date {d} is in the future, skipped")
            continue
        if kind in FLOW_KINDS:
            rows = parse_flows(kind, heads, body, d)
            out["flows"] += rows
        elif kind == "mfs":
            rows = parse_mfs(body, d)
            out["mfs"] += rows
        else:
            rows = parse_settle(heads, body, d)
            out["settle"] += rows
        out["tables"][kind] = len(rows)
        dates.append(d)
    out["date"] = max(dates) if dates else None
    days = sorted(set(dates))
    if len(days) > 1:
        out["notes"].append("the tabs show different days: " + ", ".join(days))
    return out


def inbox_dir():
    """The folder the other program drops its XML files into: the setting, or data/nccpl_inbox."""
    custom = str(db.get_setting("nccpl_inbox_dir") or "").strip()
    return Path(custom) if custom else config.DATA_DIR / "nccpl_inbox"


def set_inbox_dir(path):
    path = (path or "").strip().strip('"')
    if path:
        p = Path(path)
        if not p.is_absolute():
            raise ValueError("Give the full path of the folder, for example E:\\NCCPL")
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ValueError(f"That folder cannot be created or used: {e.strerror or e}")
    db.set_setting("nccpl_inbox_dir", path)
    return str(inbox_dir())


def inbox_files(quiet=None):
    """(ready, still being written): the .xml files waiting in the inbox."""
    quiet = INBOX_QUIET_SECONDS if quiet is None else quiet
    d = inbox_dir()
    ready, busy = [], []
    try:
        d.mkdir(parents=True, exist_ok=True)
        note = d / "README.txt"
        if not note.exists() and not str(db.get_setting("nccpl_inbox_dir") or "").strip():
            note.write_text(INBOX_NOTE, encoding="utf-8")        # only in the app's own folder, never in a folder the person chose
        for p in sorted(d.glob("*.xml")):
            if not p.is_file() or not FILE_RE.match(p.name):
                continue
            (ready if time.time() - p.stat().st_mtime >= quiet else busy).append(p)
    except OSError:
        log.exception("nccpl inbox")
    return ready, busy


NAME_DAY = re.compile(r"(20\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])")


def _file_day(p):
    """The day written in a file name (NCCPL_FIPI_LIPI_20261206.xml -> 2026-12-06), or '' when there is none."""
    m = NAME_DAY.search(p.stem)
    return "-".join(m.groups()) if m else ""


def _newest(files):
    """The latest file: the day in its name decides, the file time breaks a tie (or decides when no name has a day)."""
    return max(files, key=lambda p: (_file_day(p), p.stat().st_mtime), default=None)


def _sig(p):
    st = p.stat()
    return [int(st.st_mtime), st.st_size]


def import_xml(text, filename="file.xml"):
    """Save a parsed XML file. Returns the record (same kind as a fetch); raises ValueError when nothing usable is in it."""
    parsed = parse_xml(text)
    if not parsed["date"] or not (parsed["flows"] or parsed["var"] or parsed["mfs"] or parsed["settle"]):
        raise ValueError("No table with a date and rows was found in that XML file" + (": " + "; ".join(parsed["notes"][:3]) if parsed["notes"] else ""))
    was_new = parsed["date"] not in {r["d"] for r in db.rows("SELECT DISTINCT date d FROM nccpl_flows")} | known_dates()
    n = save(parsed)
    msg = (f"NCCPL {parsed['date']} read from {filename[:60]}: {n['flows']} flow rows"
           + "".join(f", {n[k]} {lbl}" for k, lbl in (("var", "VaR"), ("mfs", "financing"), ("settle", "settlement")) if n[k]) + " saved")
    rec = {"at": iso(), "ok": True, "message": msg, "done": [{"page": filename, "date": parsed["date"], "new_date": was_new, "tables": parsed["tables"], "rows": n,
                                                              "notes": parsed["notes"], "futures_skipped": parsed["futures"], "kb": len(text) // 1024, "raw": ""}],
           "failed": {}, "stopped": False, "date": parsed["date"], "new_date": was_new, "engine": "xml", "mode": "file"}
    db.set_kv("nccpl_last", rec)
    db.set_kv("nccpl_last_ok", iso())
    db.log_event(0, "system", msg)
    return rec


def run_inbox(quiet=None, force=False, latest_only=False):
    """Read matching XML files in the inbox that are new or have changed.
    When `latest_only=True` (default for the daily 08:45 scheduled scan), picks ONLY the latest matching file
    (by filename date YYYYMMDD, breaking ties by modification time); if that latest file is still being written,
    waits and reports waiting=1 so the scheduler retries in 2 minutes rather than loading an older file.
    When `latest_only=False`, reads all new/changed files oldest first (up to MAX_BACKLOG).
    Files are never moved. Reading a trade date again replaces it. Returns {read, failed, waiting, messages, picked}."""
    ready, busy = inbox_files(quiet)
    out = {"read": 0, "failed": 0, "waiting": len(busy), "messages": [], "picked": []}
    if latest_only:
        newest = _newest(ready + busy)
        if newest is None:
            return out
        if newest in busy:
            out["waiting"] = max(out["waiting"], 1)
            return out
        files = [newest]
    else:
        files = sorted(ready, key=lambda p: (_file_day(p), p.stat().st_mtime, p.name))[-MAX_BACKLOG:]
    seen = db.get_kv("nccpl_inbox_seen") or {}
    for f in files:
        old = seen.get(f.name)
        if old and old.get("sig") == _sig(f) and not force:
            continue
        entry = {"sig": _sig(f), "at": iso(), "ok": False, "why": "", "date": ""}
        try:
            if f.stat().st_size > MAX_XML:
                raise ValueError("The file is larger than 20 MB")
            rec = import_xml(f.read_text(encoding="utf-8-sig"), f.name)
            entry.update(ok=True, date=rec["date"])
            out["read"] += 1
            out["picked"].append(f.name)
            out["messages"].append(rec["message"])
        except (ValueError, UnicodeDecodeError, OSError) as e:
            why = "The file is not UTF-8 text" if isinstance(e, UnicodeDecodeError) else str(e)[:300]
            entry["why"] = why
            out["failed"] += 1
            out["messages"].append(f"{f.name}: {why}")
            db.set_kv("nccpl_last", {"at": iso(), "ok": False, "message": f"{f.name}: {why}", "done": [], "failed": {f.name: why}, "stopped": False})
            db.log_event(0, "system", f"NCCPL file {f.name} could not be read: {why}")
        seen[f.name] = entry
    for k in sorted(seen, key=lambda n: seen[n]["at"])[:-30]:
        seen.pop(k)
    db.set_kv("nccpl_inbox_seen", seen)
    return out


# ---- when the folder is looked at: on start, daily at the scan times (default 08:45 PKT), and on the button ----
_scan_lock = threading.Lock()
_scan_boot = {"done": False}


def scan_times():
    """The daily scan times as [(hour, minute)], from the setting nccpl_scan_times ('08:45' by default)."""
    out = []
    for part in str(db.get_setting("nccpl_scan_times") or SCAN_TIMES_DEFAULT).split(","):
        m = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", part)
        if m:
            out.append((int(m.group(1)), int(m.group(2))))
    return sorted(set(out)) or [(8, 45)]


def set_scan_times(text):
    parts = [t.strip() for t in str(text or "").split(",") if t.strip()]
    if not parts:
        db.set_setting("nccpl_scan_times", "")
        return scan_times()
    for t in parts:
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
            raise ValueError(f"'{t}' is not a time like 08:45 (24-hour clock, Pakistan time)")
    db.set_setting("nccpl_scan_times", ",".join(f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" for t in parts))
    return scan_times()


def scan_now(trigger="manual", quiet=None, force=None, now=None, latest_only=None):
    """Look at the folder now and remember what happened (kv nccpl_scan). trigger: 'start' | 'HH:MM' | 'retry' | 'manual'."""
    force = trigger == "manual" if force is None else force
    quiet = 0 if trigger == "manual" and quiet is None else quiet
    if latest_only is None:
        latest_only = bool(db.get_setting("nccpl_latest_only"))
    with _scan_lock:
        out = run_inbox(quiet=quiet, force=force, latest_only=latest_only)
        st = db.get_kv("nccpl_scan", None) or {}
        now = now or now_pkt()
        st["last"] = {"at": iso(now), "trigger": trigger, "read": out["read"], "failed": out["failed"], "waiting": out["waiting"],
                      "latest_only": bool(latest_only), "picked": out.get("picked", [])}
        if out["waiting"] and trigger != "manual":
            st["retry_at"] = iso(now + timedelta(minutes=2))            # a file is still being written: look again in two minutes
        else:
            st.pop("retry_at", None)
        db.set_kv("nccpl_scan", st)
    if out["read"] or out["failed"]:
        log.info("nccpl scan (%s): %s read, %s failed", trigger, out["read"], out["failed"])
    return out


def maybe_scan(now=None):
    """Called from the scheduler tick (every minute). Scans the folder once when the app starts, then daily at each scan time
    (08:45 PKT by default, picking the latest NCCPL file after the 08:30 morning update) once per day per time, and retries
    two minutes later while a file is still being written. Returns the scan result, or None when nothing was due."""
    now = now or now_pkt()
    if not _scan_boot["done"]:
        _scan_boot["done"] = True
        return scan_now("start", now=now)
    st = db.get_kv("nccpl_scan", None) or {}
    retry = parse_iso(st.get("retry_at") or "")
    if retry and retry.tzinfo is None:
        retry = retry.replace(tzinfo=config.TZ)
    if retry and retry <= now:
        return scan_now("retry", now=now)
    today = now.date().isoformat()
    slots = st.get("slots") if st.get("day") == today else []
    due = [t for t in scan_times() if (now.hour, now.minute) >= t and f"{t[0]:02d}:{t[1]:02d}" not in slots]
    if not due:
        return None
    st = {**st, "day": today, "slots": sorted(set(slots) | {f"{t[0]:02d}:{t[1]:02d}" for t in due})}     # every overdue time counts as done: one scan covers them all
    db.set_kv("nccpl_scan", st)
    return scan_now(f"{due[-1][0]:02d}:{due[-1][1]:02d}", now=now)


def next_scan(now=None):
    """The next daily scan time after now, as an ISO string (Pakistan time)."""
    now = now or now_pkt()
    for add in range(8):
        d = (now + timedelta(days=add)).date()
        for h, m in scan_times():
            at = datetime(d.year, d.month, d.day, h, m, tzinfo=config.TZ)
            if at > now:
                return iso(at)
    return None


def inbox_status():
    d = inbox_dir()
    ready, busy = inbox_files(0)
    files = ready + busy
    seen = db.get_kv("nccpl_inbox_seen") or {}
    newest = _newest(files)
    latest_only = bool(db.get_setting("nccpl_latest_only"))
    cand = [newest] if (latest_only and newest) else files
    todo = [f for f in cand if f in busy or (seen.get(f.name) or {}).get("sig") != _sig(f)]
    recent = sorted(seen.items(), key=lambda kv: kv[1]["at"], reverse=True)
    st = db.get_kv("nccpl_scan", None) or {}
    return {"dir": str(d), "custom": bool(str(db.get_setting("nccpl_inbox_dir") or "").strip()), "files": len(files),
            "newest": newest.name if newest else "", "waiting": [f.name for f in todo][-MAX_BACKLOG:],
            "done": [f"{n} (data of {e['date']})" for n, e in recent if e.get("ok")][:3],
            "failed": [f"{n}: {e['why']}" for n, e in recent if not e.get("ok")][:2],
            "times": [f"{h:02d}:{m:02d}" for h, m in scan_times()], "latest_only": latest_only,
            "next_scan": next_scan(), "last_scan": st.get("last")}


# ---------------- storing ----------------
def known_dates():
    return {r["d"] for r in db.rows("SELECT DISTINCT date d FROM nccpl_var")}


def save(parsed):
    """Store every table read. Returns the row counts. Saving the same day again just replaces its rows."""
    n = {"var": 0, "flows": 0, "mfs": 0, "settle": 0}
    with db.tx() as c:
        for d in {r["date"] for r in parsed["var"]}:
            c.execute("DELETE FROM nccpl_var WHERE date=?", (d,))                 # a trade date is replaced as a whole, so an updated file leaves no old row behind
        for d, k in {(r["date"], r["kind"]) for r in parsed["flows"]}:
            c.execute("DELETE FROM nccpl_flows WHERE date=? AND kind=?", (d, k))
        for d in {r["date"] for r in parsed["mfs"]}:
            c.execute("DELETE FROM nccpl_mfs WHERE date=?", (d,))
        for d in {r["date"] for r in parsed["settle"]}:
            c.execute("DELETE FROM nccpl_settle WHERE date=?", (d,))
        for r in parsed["var"]:
            c.execute("INSERT OR REPLACE INTO nccpl_var(date,symbol,var_value,haircut,avg26,acc_qty,half_hour,free_float) VALUES(?,?,?,?,?,?,?,?)",
                      (r["date"], r["symbol"], r["var_value"], r["haircut"], r["avg26"], r["acc_qty"], r["half_hour"], r["free_float"]))
            n["var"] += 1
        for r in parsed["flows"]:
            cg = r.get("client_group") if r.get("client_group") is not None else client_group_of(r.get("client"))
            ibp = r.get("implied_buy_px") if "implied_buy_px" in r else implied_price(r.get("buy_val"), r.get("buy_vol"))
            isp = r.get("implied_sell_px") if "implied_sell_px" in r else implied_price(r.get("sell_val"), r.get("sell_vol"))
            c.execute("INSERT OR REPLACE INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,date_guess,client_group,implied_buy_px,implied_sell_px) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
                      (r["date"], r["kind"], r["client"], r["sec_code"], r["sector"], r["market"], r["buy_vol"], r["buy_val"], r["sell_vol"], r["sell_val"],
                       r["net_vol"], r["net_val"], r["usd"], cg, ibp, isp))
            n["flows"] += 1
        for r in parsed["mfs"]:
            c.execute("INSERT OR REPLACE INTO nccpl_mfs(date,symbol,name,open_vol,open_val,release_vol,release_val,takeup_vol,takeup_val,markup,net_vol,net_val,net_pct,"
                      "free_float,pct_financed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (r["date"], r["symbol"], r["name"], r["open_vol"], r["open_val"], r["release_vol"], r["release_val"], r["takeup_vol"], r["takeup_val"],
                       r["markup"], r["net_vol"], r["net_val"], r["net_pct"], r["free_float"], r["pct_financed"]))
            n["mfs"] += 1
        for r in parsed["settle"]:
            c.execute("INSERT OR REPLACE INTO nccpl_settle(date,symbol,name,trade_vol,trade_val,uin_vol,uin_val,pct_vol,pct_val) VALUES(?,?,?,?,?,?,?,?,?)",
                      (r["date"], r["symbol"], r["name"], r["trade_vol"], r["trade_val"], r["uin_vol"], r["uin_val"], r["pct_vol"], r["pct_val"]))
            n["settle"] += 1
    if n["flows"]:
        try:
            from . import horizon, topstocks
            horizon.clear_cache()
            topstocks._cache.clear()
        except Exception:
            pass
    return n


def save_raw(name, html):
    d = config.DATA_DIR / "nccpl_raw"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.html").write_text(html, encoding="utf-8")
    dated = d / f"{name}-{now_pkt().strftime('%Y%m%d-%H%M')}.html"
    dated.write_text(html, encoding="utf-8")
    old = sorted(d.glob(f"{name}-*.html"))
    for p in old[:-KEEP_RAW]:
        try:
            p.unlink()
        except OSError:
            pass
    return str(d / f"{name}.html")


def fetch_page(name="market", engine=None, mode=None):
    """Download the market-information page, keep the raw HTML, read its tables and store them. Returns a summary dict."""
    html = http_get(page_url(name), engine, mode)
    raw = save_raw(name, html)
    parsed = parse_page(html)
    was_new = bool(parsed["date"]) and parsed["date"] not in known_dates()
    n = save(parsed) if parsed["date"] else {"var": 0, "flows": 0, "mfs": 0, "settle": 0}
    return {"page": name, "kb": len(html) // 1024, "date": parsed["date"], "new_date": was_new, "tables": parsed["tables"], "futures_skipped": parsed["futures"],
            "notes": parsed["notes"], "rows": n, "raw": raw}


def fetch_all(pages=None, engine=None, mode=None, progress=None):
    names = list(pages or ("market",))
    for n in names:
        if n not in PAGES:
            raise ValueError("Unknown NCCPL page: " + str(n))
    if config.demo_mode():
        raise ValueError("Demo mode is on, so there is no network")
    done, failed, stopped = [], {}, None
    for i, n in enumerate(names):
        if progress:
            progress(i, len(names), n)
        try:
            r = fetch_page(n, engine, mode)
        except Blocked as e:
            stopped = str(e)
            break
        except (FetchError, ValueError) as e:
            failed[n] = str(e)[:200]
            continue
        except Exception as e:
            log.exception("nccpl %s", n)
            failed[n] = "unexpected error: " + type(e).__name__
            continue
        done.append(r)
        if not r["date"]:
            failed[n] = "page loaded but no table with a date was found (try the browser mode; the raw page is saved)"
    got = {k: sum(d["rows"][k] for d in done) for k in ("var", "flows", "mfs", "settle")}
    ok = bool(done) and not failed and not stopped and any(got.values())
    day = next((d["date"] for d in done if d["date"]), None)
    msg = (f"NCCPL {day or '?'}: {got['var']} VaR, {got['flows']} flow, {got['mfs']} financing and {got['settle']} settlement rows saved"
           + ("" if ok else " (problem)"))
    if failed:
        msg += "; " + "; ".join(f"{k}: {v}" for k, v in failed.items())
    if stopped:
        msg += f". Stopped: {stopped}"
    rec = {"at": iso(), "ok": ok, "message": msg, "done": done, "failed": failed, "stopped": bool(stopped), "date": day,
           "new_date": any(d["new_date"] for d in done), "engine": engine or settings()[0], "mode": mode or settings()[1]}
    db.set_kv("nccpl_last", rec)
    if ok:
        db.set_kv("nccpl_last_ok", iso())
        db.log_event(0, "system", msg)
    return rec


def import_page(html, filename="saved page"):
    """Read a market-information page that was saved from the person's own browser (Save page as, complete). Same tables, same rules as a download,
    and no request to NCCPL at all. Returns the same kind of record as a fetch."""
    if len(html or "") < 500:
        raise ValueError("That file is empty or too small to be the NCCPL page")
    parsed = parse_page(html)
    if not parsed["date"]:
        raise ValueError("No NCCPL table with a date was found in that file. Open the Market Information page, wait until the tables are filled in, "
                         "then save it with Ctrl+S as 'Webpage, Complete' (not 'HTML only') and import that file.")
    was_new = parsed["date"] not in known_dates()
    n = save(parsed)
    save_raw("market", html)
    msg = (f"NCCPL {parsed['date']} imported from {filename[:60]}: {n['var']} VaR, {n['flows']} flow, {n['mfs']} financing and {n['settle']} settlement rows saved")
    rec = {"at": iso(), "ok": True, "message": msg, "done": [{"page": "market", "date": parsed["date"], "new_date": was_new, "tables": parsed["tables"], "rows": n,
                                                              "notes": parsed["notes"], "futures_skipped": parsed["futures"], "kb": len(html) // 1024, "raw": ""}],
           "failed": {}, "stopped": False, "date": parsed["date"], "new_date": was_new, "engine": "import", "mode": "file"}
    db.set_kv("nccpl_last", rec)
    db.set_kv("nccpl_last_ok", iso())
    db.log_event(0, "system", msg)
    return rec


def start_fetch(pages=None, daily=False):
    with _lock:
        if _state["running"]:
            raise ValueError("A fetch is already running")
        _state.update(running=True, message="Starting...", done=0, total=0)

    def progress(i, n, name):
        with _lock:
            _state.update(done=i, total=n, message=f"Reading {name} ({i + 1} of {n})")

    def work():
        rec = None
        try:
            rec = fetch_all(pages, progress=progress)
        except Exception as e:
            log.exception("nccpl fetch")
            db.set_kv("nccpl_last", {"at": iso(), "ok": False, "message": f"{type(e).__name__}: {e}"[:300], "done": [], "failed": {}, "stopped": False})
        finally:
            with _lock:
                _state.update(running=False, message="")
        if daily:
            _daily_after(rec)
    threading.Thread(target=work, daemon=True, name="nccpl-fetch").start()
    return {"started": True}


# ---------------- sector flows for the Top 10 screener ----------------
FLOW_DAYS = 5
OTHER_SECTOR = "S1111"
NCCPL_SECTORS = {"S0005": "Cement", "S0007": "Fertilizer", "S0008": "Food and Personal Care Products", "S0019": "Oil and Gas Exploration Companies",
                 "S0020": "Oil and Gas Marketing Companies", "S0023": "Power Generation and Distribution", "S0026": "Commercial Banks",
                 "S0028": "Technology and Communication", "S0029": "Textile Composite", OTHER_SECTOR: "All other Sectors"}
# PSX's own sector codes (the market summary file) -> the NCCPL sector that holds them. Every PSX sector without its own NCCPL line is "All other Sectors", as at NCCPL.
PSX_TO_NCCPL = {"0804": "S0005", "0809": "S0007", "0810": "S0008", "0820": "S0019", "0821": "S0020", "0824": "S0023", "0807": "S0026", "0828": "S0028", "0829": "S0029"}
PSX_SHORT = {"S0005": "Cement", "S0007": "Fertilizer", "S0008": "Food & Personal Care", "S0019": "Oil & Gas Exploration", "S0020": "Oil & Gas Marketing",
             "S0023": "Power", "S0026": "Banks", "S0028": "Technology", "S0029": "Textile Composite", OTHER_SECTOR: "Other sectors"}
# Short pill names for the PSX sectors that have no NCCPL line of their own (they all sit in S1111). Checked against the live portal's company pages (Dec 2026).
OTHER_NAMES = {"0801": "Automobile", "0802": "Auto Parts", "0803": "Cable & Electrical", "0805": "Chemical", "0806": "Closed-End Funds", "0808": "Engineering",
               "0811": "Glass & Ceramics", "0812": "Insurance", "0813": "Investment Banks", "0815": "Leasing", "0816": "Leather", "0818": "Miscellaneous",
               "0819": "Modarabas", "0822": "Paper & Packaging", "0823": "Pharma", "0825": "Refinery", "0826": "Sugar", "0827": "Synthetic & Rayon",
               "0830": "Textile Spinning", "0831": "Textile Weaving", "0832": "Tobacco", "0833": "Transport", "0834": "Vanaspati", "0835": "Woollen",
               "0836": "REITs", "0837": "ETFs", "0838": "Property", "0839": "Apparel"}
_NAME_TO_CODE = {_norm(v.replace(" and ", " & ")): k for k, v in NCCPL_SECTORS.items()}
_NAME_TO_CODE.update({_norm(v): k for k, v in NCCPL_SECTORS.items()})


def sector_for(raw):
    """(NCCPL sector code, short name for a pill) of a stock, from its PSX sector (a code like '0804' or a name like 'CEMENT')."""
    text = str(raw or "").strip()
    if not text:
        return OTHER_SECTOR, PSX_SHORT[OTHER_SECTOR]
    if text.isdigit():
        text = text.zfill(4)
        code = PSX_TO_NCCPL.get(text, OTHER_SECTOR)
        return code, PSX_SHORT[code] if code != OTHER_SECTOR else OTHER_NAMES.get(text, PSX_SHORT[OTHER_SECTOR])
    code = _NAME_TO_CODE.get(_norm(text.replace("&", " and ")))
    if code:
        return code, PSX_SHORT[code]
    return OTHER_SECTOR, text.title()[:28]


def sector_flows(days=FLOW_DAYS):
    """Granular institutional vs retail cash (REG) flows + Futures (FUT) divergence per sector over the newest `days` saved trading days.

    STRICT ISOLATION: BNB (Debt Market, S0036) and TOTAL/GRAND-TOTAL rows are NEVER included in equity sector scores.
    - Cash equity score (`inst`, `foreign_smart`, `local_inst`, `broker_prop`, `retail`, implied institutional prices): MARKET TYPE = 'REG'.
    - Futures divergence (`fut_retail`, `fut_broker`, `fut_overseas`, `fut_smart`, `fut_crowding`, `fut_aligned`): MARKET TYPE = 'FUT'.
    """
    out = {"available": False, "dates": [], "days_used": 0, "days_wanted": days, "sectors": {}, "top_inflow": None, "top_outflow": None}
    dates = [r["d"] for r in db.rows("SELECT DISTINCT date d FROM nccpl_flows WHERE kind IN ('fipi_sector','lipi_sector') AND market='REG' "
                                       "AND sec_code<>'' AND sec_code<>? ORDER BY date DESC LIMIT ?", (DEBT_SECTOR, days))]
    if not dates:
        return out
    dmark = ",".join("?" * len(dates))
    reg_rows = db.rows(
        f"SELECT sec_code, MAX(sector) sector, client, SUM(COALESCE(buy_vol,0)) bv, SUM(COALESCE(buy_val,0)) bval, "
        f"SUM(COALESCE(sell_vol,0)) sv, SUM(COALESCE(sell_val,0)) sval, SUM(COALESCE(net_val,0)) n "
        f"FROM nccpl_flows WHERE kind IN ('fipi_sector','lipi_sector') AND market='REG' "
        f"AND sec_code<>'' AND sec_code<>? AND client<>'ALL' AND date IN ({dmark}) GROUP BY sec_code, client",
        (DEBT_SECTOR,) + tuple(dates),
    )
    secs = {}
    inst_px_acc = {}  # sec_code -> [buy_val, buy_vol, sell_val, sell_vol] across institutional buyers/sellers
    for r in reg_rows:
        code = r["sec_code"]
        sec = secs.setdefault(code, {
            "code": code, "sector": r["sector"] or NCCPL_SECTORS.get(code, code),
            "inst": 0.0, "retail": 0.0, "foreign_smart": 0.0, "local_inst": 0.0, "broker_prop": 0.0,
            "implied_buy_px": None, "implied_sell_px": None,
            "fut_retail": 0.0, "fut_broker": 0.0, "fut_overseas": 0.0, "fut_smart": 0.0,
            "fut_crowding": False, "fut_aligned": False, "fut_signal": "neutral", "fut_note": "",
            "parts": {},
        })
        cl = (r["client"] or "").upper()
        v = float(r["n"] or 0.0)
        if cl in INSTITUTIONS or cl in RETAIL:
            sec["parts"][cl] = v
        if cl in INSTITUTIONS:
            sec["inst"] += v
        grp = client_group_of(cl)
        if grp == "foreign_smart":
            sec["foreign_smart"] += v
        elif grp == "local_inst":
            sec["local_inst"] += v
        elif grp == "broker_prop":
            sec["broker_prop"] += v
        elif grp == "retail":
            sec["retail"] += v
        if grp in ("foreign_smart", "local_inst"):
            acc = inst_px_acc.setdefault(code, [0.0, 0.0, 0.0, 0.0])
            acc[0] += abs(float(r["bval"] or 0.0))
            acc[1] += abs(float(r["bv"] or 0.0))
            acc[2] += abs(float(r["sval"] or 0.0))
            acc[3] += abs(float(r["sv"] or 0.0))

    # Futures (FUT) positioning over the same trading dates (strictly excluding S0036 / BNB)
    fut_rows = db.rows(
        f"SELECT sec_code, MAX(sector) sector, client, SUM(COALESCE(net_val,0)) n, SUM(COALESCE(net_vol,0)) nv "
        f"FROM nccpl_flows WHERE kind IN ('fipi_sector','lipi_sector') AND market='FUT' "
        f"AND sec_code<>'' AND sec_code<>? AND client<>'ALL' AND date IN ({dmark}) GROUP BY sec_code, client",
        (DEBT_SECTOR,) + tuple(dates),
    )
    for r in fut_rows:
        code = r["sec_code"]
        if code not in secs:
            continue
        sec = secs[code]
        cl = (r["client"] or "").upper()
        v = float(r["n"] or 0.0)
        if cl == "INDIVIDUALS":
            sec["fut_retail"] += v
        elif cl == "BROKER PROPRIETARY TRADING":
            sec["fut_broker"] += v
        elif cl == "OVERSEAS PAKISTANI":
            sec["fut_overseas"] += v

    for code, sec in secs.items():
        for k in ("inst", "retail", "foreign_smart", "local_inst", "broker_prop", "fut_retail", "fut_broker", "fut_overseas"):
            sec[k] = round(sec[k], 2)
        sec["fut_smart"] = round(sec["fut_broker"] + sec["fut_overseas"], 2)
        acc = inst_px_acc.get(code)
        if acc:
            sec["implied_buy_px"] = implied_price(acc[0], acc[1])
            sec["implied_sell_px"] = implied_price(acc[2], acc[3])
        # Futures divergence signals
        if sec["fut_retail"] >= FUT_CROWDING_MIN_PKR and sec["inst"] < 0:
            sec["fut_crowding"] = True
            sec["fut_signal"] = "crowding"
            sec["fut_note"] = (f"Leveraged Retail Crowding: Individuals net bought +PKR {sec['fut_retail'] / 1e6:,.1f}M in FUT "
                               f"while institutions net sold -PKR {abs(sec['inst']) / 1e6:,.1f}M in REG")
        elif sec["inst"] > 0 and sec["fut_smart"] >= FUT_ALIGN_MIN_PKR:
            sec["fut_aligned"] = True
            sec["fut_signal"] = "aligned"
            sec["fut_note"] = (f"REG + FUT Aligned: Institutions bought +PKR {sec['inst'] / 1e6:,.1f}M in REG "
                               f"and Broker Prop / Overseas added +PKR {sec['fut_smart'] / 1e6:,.1f}M in FUT")

    out.update(available=bool(secs), dates=sorted(dates), days_used=len(dates), sectors=secs)
    named = [x for x in secs.values() if x["code"] != OTHER_SECTOR] or list(secs.values())
    if named:
        best, worst = max(named, key=lambda x: x["inst"]), min(named, key=lambda x: x["inst"])
        out["top_inflow"] = best if best["inst"] > 0 else None
        out["top_outflow"] = worst if worst["inst"] < 0 else None
    return out


# ---------------- reading it back ----------------
def latest(table):
    return db.row(f"SELECT MAX(date) d, COUNT(DISTINCT date) days FROM {table}")


def var_for(symbols=None):
    """{symbol: latest VaR row}. With no symbols: every stock on the newest date."""
    d = latest("nccpl_var")["d"]
    if not d:
        return {}
    rows = db.rows("SELECT * FROM nccpl_var WHERE date=?", (d,))
    want = set(symbols) if symbols else None
    return {r["symbol"]: dict(r) for r in rows if want is None or r["symbol"] in want}


def signals_for(symbols):
    """{symbol: what NCCPL says about it}: VaR, haircut, a 'thin' flag (a 26-week average of 0 and the top haircut: the stock hardly trades), % settled in investor accounts,
    and the % of the free float financed. Display only: nothing buys or sells because of it."""
    want = [s.upper() for s in symbols]
    out = {s: {} for s in want}
    if not want:
        return out
    for s, r in var_for(want).items():
        out[s].update(var_date=r["date"], var_value=r["var_value"], haircut=r["haircut"],
                      thin=bool(not r["avg26"] and (r["haircut"] or 0) >= 60))
    d = latest("nccpl_settle")["d"]
    if d:
        for r in db.rows("SELECT * FROM nccpl_settle WHERE date=?", (d,)):
            if r["symbol"] in out:
                out[r["symbol"]].update(settle_date=d, settled_pct=r["pct_val"], traded_value=r["trade_val"])
    d = latest("nccpl_mfs")["d"]
    if d:
        for r in db.rows("SELECT * FROM nccpl_mfs WHERE date=?", (d,)):
            if r["symbol"] in out:
                out[r["symbol"]].update(mfs_date=d, financed_pct=r["pct_financed"], financed_value=r["net_val"])
    return {k: v for k, v in out.items()}


def _flow_block(date):
    """Market-level flows of the day: FIPI/LIPI summary cards, Top KPI strip (Net Equity Flow, Debt/BNB Liquidity Shift,
    Total Block Deals NDM), 4-group Cash REG Sector Moves with Implied Avg Buy Price, Negotiated Block Deals (NDM),
    and Futures (FUT) Positioning by Sector. BNB is strictly isolated from equity sector metrics."""
    out = {}
    for kind in ("fipi_sum", "lipi_sum"):
        rows = db.rows("SELECT * FROM nccpl_flows WHERE date=? AND kind=? ORDER BY (client='ALL'), client, market", (date, kind))
        out[kind[:4]] = [{"client": r["client"], "segment": r["market"], "buy": r["buy_val"], "sell": r["sell_val"], "net": r["net_val"], "usd": r["usd"]}
                         for r in rows if r["market"] in ("EQUITY", "TOTAL")]

    # 1) Cash REG sector moves (strictly excluding BNB / S0036)
    reg_rows = db.rows(
        "SELECT kind, client, sec_code, sector, buy_vol, buy_val, sell_vol, sell_val, net_vol, net_val, usd "
        "FROM nccpl_flows WHERE date=? AND kind IN ('fipi_sector','lipi_sector') AND market='REG' "
        "AND sec_code<>'' AND sec_code<>? AND client<>'ALL'",
        (date, DEBT_SECTOR),
    )
    secs = {}
    inst_buy_acc = {}   # sec_code -> [buy_val, buy_vol, sell_val, sell_vol]
    top_buyers = {}     # sec_code -> best institutional buyer row
    for r in reg_rows:
        code = r["sec_code"]
        sec = secs.setdefault(code, {
            "sec_code": code, "sector": r["sector"] or NCCPL_SECTORS.get(code, code),
            "fipi": 0.0, "lipi": 0.0,
            "foreign_smart": 0.0, "local_inst": 0.0, "broker_prop": 0.0, "retail": 0.0,
            "reg_inst_net": 0.0,
            "implied_buy_px": None, "implied_sell_px": None, "top_buyer": None,
            "fut_signal": "neutral", "fut_crowding": False, "fut_aligned": False, "fut_note": "",
        })
        nv = float(r["net_val"] or 0.0)
        sec[r["kind"][:4]] += nv
        cl = (r["client"] or "").upper()
        grp = client_group_of(cl)
        if grp in ("foreign_smart", "local_inst", "broker_prop", "retail"):
            sec[grp] += nv
        if cl in INSTITUTIONS:
            sec["reg_inst_net"] += nv
        if grp in ("foreign_smart", "local_inst"):
            bv, bval = abs(float(r["buy_vol"] or 0.0)), abs(float(r["buy_val"] or 0.0))
            sv, sval = abs(float(r["sell_vol"] or 0.0)), abs(float(r["sell_val"] or 0.0))
            acc = inst_buy_acc.setdefault(code, [0.0, 0.0, 0.0, 0.0])
            acc[0] += bval
            acc[1] += bv
            acc[2] += sval
            acc[3] += sv
            if bval > 0 and bv > 0:
                cur_best = top_buyers.get(code)
                # Prefer institutional net buyers with the largest buy value; fall back to largest gross buy value
                score_key = (1 if nv > 0 else 0, max(nv, 0.0), bval)
                if cur_best is None or score_key > cur_best[0]:
                    top_buyers[code] = (score_key, {
                        "client": cl, "buy_val": round(bval, 2), "buy_vol": round(bv, 2),
                        "net_val": round(nv, 2), "implied_buy_px": implied_price(bval, bv),
                    })

    # 2) Futures (FUT) positioning by sector (strictly excluding BNB / S0036)
    fut_rows = db.rows(
        "SELECT client, sec_code, sector, buy_vol, buy_val, sell_vol, sell_val, net_vol, net_val, usd "
        "FROM nccpl_flows WHERE date=? AND kind IN ('fipi_sector','lipi_sector') AND market='FUT' "
        "AND sec_code<>'' AND sec_code<>? AND client<>'ALL'",
        (date, DEBT_SECTOR),
    )
    fut_by_sec = {}
    for r in fut_rows:
        code = r["sec_code"]
        fsec = fut_by_sec.setdefault(code, {
            "sec_code": code, "sector": r["sector"] or NCCPL_SECTORS.get(code, code),
            "individuals_net": 0.0, "individuals_vol": 0.0,
            "broker_prop_net": 0.0, "broker_prop_vol": 0.0,
            "overseas_net": 0.0, "overseas_vol": 0.0,
            "other_inst_net": 0.0, "other_inst_vol": 0.0,
            "reg_inst_net": 0.0,
            "crowding": False, "aligned_bullish": False, "fut_signal": "neutral", "fut_note": "",
        })
        cl = (r["client"] or "").upper()
        nval, nvol = float(r["net_val"] or 0.0), float(r["net_vol"] or 0.0)
        if cl == "INDIVIDUALS":
            fsec["individuals_net"] += nval
            fsec["individuals_vol"] += nvol
        elif cl == "BROKER PROPRIETARY TRADING":
            fsec["broker_prop_net"] += nval
            fsec["broker_prop_vol"] += nvol
        elif cl == "OVERSEAS PAKISTANI":
            fsec["overseas_net"] += nval
            fsec["overseas_vol"] += nvol
        else:
            fsec["other_inst_net"] += nval
            fsec["other_inst_vol"] += nvol

    for code, sec in secs.items():
        for k in ("fipi", "lipi", "foreign_smart", "local_inst", "broker_prop", "retail", "reg_inst_net"):
            sec[k] = round(sec[k], 2)
        tb = top_buyers.get(code)
        acc = inst_buy_acc.get(code)
        if tb:
            sec["top_buyer"] = tb[1]
            sec["implied_buy_px"] = tb[1]["implied_buy_px"]
        elif acc:
            sec["implied_buy_px"] = implied_price(acc[0], acc[1])
        if acc:
            sec["implied_sell_px"] = implied_price(acc[2], acc[3])
        fsec = fut_by_sec.get(code)
        if fsec:
            fsec["reg_inst_net"] = sec["reg_inst_net"]
            fut_smart = fsec["broker_prop_net"] + fsec["overseas_net"]
            if fsec["individuals_net"] >= FUT_CROWDING_MIN_PKR and sec["reg_inst_net"] < 0:
                fsec["crowding"] = True
                fsec["fut_signal"] = "crowding"
                fsec["fut_note"] = "Leveraged Retail Crowding (Individuals buying FUT while institutions sell REG)"
            elif sec["reg_inst_net"] > 0 and fut_smart >= FUT_ALIGN_MIN_PKR:
                fsec["aligned_bullish"] = True
                fsec["fut_signal"] = "aligned"
                fsec["fut_note"] = "REG + FUT Aligned Bullish (Institutional REG inflow + Broker/Overseas FUT inflow)"
            sec["fut_signal"] = fsec["fut_signal"]
            sec["fut_crowding"] = fsec["crowding"]
            sec["fut_aligned"] = fsec["aligned_bullish"]
            sec["fut_note"] = fsec["fut_note"]

    for fsec in fut_by_sec.values():
        for k in ("individuals_net", "individuals_vol", "broker_prop_net", "broker_prop_vol",
                  "overseas_net", "overseas_vol", "other_inst_net", "other_inst_vol", "reg_inst_net"):
            fsec[k] = round(fsec[k], 2)

    # 3) Negotiated Block Deals (NDM) Today (all non-zero NDM rows, strictly excluding S0036 / BNB)
    ndm_rows = db.rows(
        "SELECT kind, client, sec_code, sector, buy_vol, buy_val, sell_vol, sell_val, net_vol, net_val, usd "
        "FROM nccpl_flows WHERE date=? AND kind IN ('fipi_sector','lipi_sector') AND market='NDM' "
        "AND sec_code<>? AND client<>'ALL'",
        (date, DEBT_SECTOR),
    )
    ndm_deals = []
    for r in ndm_rows:
        bval, sval, nval = float(r["buy_val"] or 0.0), float(r["sell_val"] or 0.0), float(r["net_val"] or 0.0)
        bvol, svol, nvol = float(r["buy_vol"] or 0.0), float(r["sell_vol"] or 0.0), float(r["net_vol"] or 0.0)
        if abs(bval) == 0 and abs(sval) == 0 and abs(nval) == 0:
            continue
        ibp = implied_price(bval, bvol)
        isp = implied_price(sval, svol)
        deal_px = ibp if (nval > 0 and ibp) else (isp if (nval < 0 and isp) else implied_price(abs(bval) + abs(sval), abs(bvol) + abs(svol)))
        ndm_deals.append({
            "client": r["client"], "client_group": client_group_of(r["client"]), "side": r["kind"][:4],
            "sec_code": r["sec_code"], "sector": r["sector"] or NCCPL_SECTORS.get(r["sec_code"], r["sec_code"]),
            "buy_vol": round(bvol, 2), "buy_val": round(bval, 2),
            "sell_vol": round(svol, 2), "sell_val": round(sval, 2),
            "net_vol": round(nvol, 2), "net_val": round(nval, 2),
            "usd": round(float(r["usd"] or 0.0), 2),
            "implied_buy_px": ibp, "implied_sell_px": isp, "implied_deal_px": deal_px,
        })
    ndm_deals.sort(key=lambda x: -max(abs(x["net_val"]), abs(x["buy_val"]), abs(x["sell_val"])))

    # 4) Top KPI strip: Net Equity Flow, Debt/BNB Liquidity Shift (isolated!), Total Block Deals NDM
    fipi_tot = next((x for x in out["fipi"] if x["client"] == "ALL"), None)
    lipi_tot = next((x for x in out["lipi"] if x["client"] == "ALL"), None)
    foreign_eq_net = float(fipi_tot["net"]) if fipi_tot and fipi_tot.get("net") is not None else round(sum(s["fipi"] for s in secs.values()), 2)
    local_eq_net = float(lipi_tot["net"]) if lipi_tot and lipi_tot.get("net") is not None else round(-foreign_eq_net, 2)
    eq_gross = float((fipi_tot or {}).get("buy") or 0.0) + float((lipi_tot or {}).get("buy") or 0.0)

    bnb_rows = db.rows(
        "SELECT client, buy_vol, buy_val, sell_vol, sell_val, net_vol, net_val "
        "FROM nccpl_flows WHERE date=? AND kind IN ('fipi_sector','lipi_sector') AND (market='BNB' OR sec_code=?) AND client<>'ALL'",
        (date, DEBT_SECTOR),
    )
    bnb_shift = round(sum(max(float(r["net_val"] or 0.0), 0.0) for r in bnb_rows), 2)
    bnb_gross_buy = round(sum(abs(float(r["buy_val"] or 0.0)) for r in bnb_rows), 2)
    bnb_gross_sell = round(sum(abs(float(r["sell_val"] or 0.0)) for r in bnb_rows), 2)
    if bnb_shift == 0 and bnb_gross_buy > 0:
        bnb_shift = bnb_gross_buy
    bnb_sorted = sorted(bnb_rows, key=lambda r: float(r["net_val"] or 0.0))
    bnb_top_buyer = ({"client": bnb_sorted[-1]["client"], "net_val": round(float(bnb_sorted[-1]["net_val"] or 0.0), 2)}
                     if bnb_sorted and float(bnb_sorted[-1]["net_val"] or 0.0) > 0 else None)
    bnb_top_seller = ({"client": bnb_sorted[0]["client"], "net_val": round(float(bnb_sorted[0]["net_val"] or 0.0), 2)}
                      if bnb_sorted and float(bnb_sorted[0]["net_val"] or 0.0) < 0 else None)

    ndm_total = round(sum(abs(d["buy_val"]) for d in ndm_deals), 2)
    if ndm_total == 0:
        ndm_total = round(sum(abs(d["sell_val"]) for d in ndm_deals), 2)
    ndm_net_shift = round(sum(max(d["net_val"], 0.0) for d in ndm_deals), 2)

    out["kpis"] = {
        "net_equity_flow_pkr": round(foreign_eq_net, 2),
        "foreign_equity_net": round(foreign_eq_net, 2),
        "local_equity_net": round(local_eq_net, 2),
        "equity_gross_turnover": round(eq_gross, 2),
        "bnb_liquidity_shift_pkr": bnb_shift,
        "bnb_gross_buy": bnb_gross_buy,
        "bnb_gross_sell": bnb_gross_sell,
        "bnb_top_buyer": bnb_top_buyer,
        "bnb_top_seller": bnb_top_seller,
        "bnb_count": len(bnb_rows),
        "ndm_total_pkr": ndm_total,
        "ndm_net_shift_pkr": ndm_net_shift,
        "ndm_deal_count": len(ndm_deals),
    }
    out["sectors"] = sorted(secs.values(), key=lambda x: -max(abs(x["foreign_smart"]), abs(x["local_inst"]), abs(x["fipi"])))[:10]
    out["ndm_deals"] = ndm_deals
    out["fut_positioning"] = sorted(fut_by_sec.values(), key=lambda x: -(abs(x["individuals_net"]) + abs(x["broker_prop_net"]) + abs(x["overseas_net"])))
    return out


def summary():
    v, f = latest("nccpl_var"), latest("nccpl_flows")
    m, st = latest("nccpl_mfs"), latest("nccpl_settle")
    out = {"var_date": v["d"], "var_days": v["days"], "flow_date": f["d"], "flow_days": f["days"], "mfs_date": m["d"], "settle_date": st["d"],
           "var_stocks": 0, "var_top": [], "thin": 0, "flows": None, "mfs_top": [], "mfs_total": None, "settle_high": [], "settle_low": []}
    if v["d"]:
        out["var_stocks"] = db.row("SELECT COUNT(*) n FROM nccpl_var WHERE date=?", (v["d"],))["n"]
        out["thin"] = db.row("SELECT COUNT(*) n FROM nccpl_var WHERE date=? AND (avg26 IS NULL OR avg26=0) AND haircut>=60", (v["d"],))["n"]
        out["var_top"] = [dict(r) for r in db.rows("SELECT * FROM nccpl_var WHERE date=? AND var_value IS NOT NULL ORDER BY var_value DESC, symbol LIMIT 10", (v["d"],))]
    if f["d"]:
        out["flows"] = _flow_block(f["d"])
    if m["d"]:
        out["mfs_total"] = db.row("SELECT COUNT(*) n, SUM(net_val) val FROM nccpl_mfs WHERE date=?", (m["d"],))
        out["mfs_total"] = dict(out["mfs_total"])
        out["mfs_top"] = [dict(r) for r in db.rows("SELECT symbol, name, net_val, pct_financed FROM nccpl_mfs WHERE date=? AND pct_financed IS NOT NULL "
                                                  "ORDER BY pct_financed DESC LIMIT 10", (m["d"],))]
    if st["d"]:
        base = "SELECT symbol, name, trade_val, pct_val FROM nccpl_settle WHERE date=? AND pct_val IS NOT NULL AND trade_val>=10000000 "
        out["settle_high"] = [dict(r) for r in db.rows(base + "ORDER BY pct_val DESC LIMIT 8", (st["d"],))]
        out["settle_low"] = [dict(r) for r in db.rows(base + "ORDER BY pct_val ASC LIMIT 8", (st["d"],))]
    return out


def status():
    engine, mode = settings()
    from . import investing_scrapling as sc
    ok_http, why_http = sc.available("http")
    ok_br, why_br = sc.available("browser")
    with _lock:
        st = dict(_state)
    return {"engine": engine, "mode": mode, "scrapling_http": {"ok": ok_http, "reason": why_http}, "scrapling_browser": {"ok": ok_br, "reason": why_br},
            "blocked_until": iso(blocked_until()) if is_blocked() else None, "block_reason": db.get_kv("nccpl_block_reason", "") if is_blocked() else "",
            "last": db.get_kv("nccpl_last", None), "last_ok": db.get_kv("nccpl_last_ok", None), "daily": bool(db.get_setting("nccpl_daily")),
            "daily_state": daily_state(), "inbox": inbox_status(), "running": st["running"], "progress": st, "summary": summary()}


# ---------------- once a day, after the market has closed ----------------
# NCCPL publishes after the close, at an hour that is not fixed. So the saver does not wait for one hour: from 17:30 on a weekday it opens
# the page, and if the page still shows the old date it tries again 30 minutes later, until 23:00. The first time a new date appears, the
# day is done.
DAILY_START = (17, 30)
DAILY_END = (23, 0)
RETRY_MIN = 30


def daily_state():
    st = db.get_kv("nccpl_daily", None) or {}
    return {"day": st.get("day"), "done": bool(st.get("done")), "tries": st.get("tries", 0), "next_at": st.get("next_at"), "gave_up": bool(st.get("gave_up"))}


def _daily_after(rec):
    """Called when a daily fetch ends: done when a new date was saved, otherwise ask again in 30 minutes (the scheduler checks every minute)."""
    st = db.get_kv("nccpl_daily", None) or {}
    now = now_pkt()
    if rec and rec.get("ok") and rec.get("new_date"):
        st.update(done=True, next_at=None, done_at=iso(now), date=rec.get("date"))
    elif rec and rec.get("stopped"):
        st.update(next_at=iso(now + timedelta(minutes=PAUSE_MIN)))
    else:
        st.update(next_at=iso(now + timedelta(minutes=RETRY_MIN)))
    db.set_kv("nccpl_daily", st)


def maybe_daily(now=None):
    """Called from the scheduler tick. Starts one fetch when it is due; returns True when it started one."""
    if not db.get_setting("nccpl_daily") or config.demo_mode() or is_blocked():
        return False
    now = now or now_pkt()
    if now.weekday() >= 5 or (now.hour, now.minute) < DAILY_START:
        return False
    today = now.date().isoformat()
    st = db.get_kv("nccpl_daily", None) or {}
    if st.get("day") != today:
        st = {"day": today, "done": False, "tries": 0, "next_at": None}
    if st.get("done") or st.get("gave_up"):
        return False
    if (now.hour, now.minute) >= DAILY_END:
        st["gave_up"] = True
        db.set_kv("nccpl_daily", st)
        db.log_event(0, "system", "NCCPL: no new market data appeared today (holiday, or the page did not update before 23:00)")
        return False
    nxt = parse_iso(st.get("next_at") or "")
    if nxt and nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=config.TZ)
    if nxt and nxt > now:
        return False
    st["tries"] = st.get("tries", 0) + 1
    st["next_at"] = iso(now + timedelta(minutes=RETRY_MIN))        # in case this process stops mid-fetch; _daily_after refines it
    db.set_kv("nccpl_daily", st)
    try:
        start_fetch(daily=True)
    except ValueError:
        return False
    return True
