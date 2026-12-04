"""NCCPL market information (https://www.nccpl.com.pk/market-information): VaR margins per stock, and the foreign (FIPI) and local (LIPI)
investor flows. Read-only data for the Score Lab and the risk checks; nothing here trades.

The pages are downloaded with Scrapling by default (http mode, or browser mode if the tables are filled in by JavaScript); the built-in
download is the other choice. Everything is polite: 2 to 4 seconds between pages, and a 403/429/503 or a challenge page pauses every
NCCPL request for 30 minutes. It never tries to get around a challenge.

The parser does not depend on where a table sits on the page: it reads every HTML table and recognises it by its column names, so a
re-ordered page still works. If a page changes shape, the raw HTML of every fetch is saved in data/nccpl_raw so the parser can be tuned.
"""
import logging
import random
import re
import threading
import time
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from . import config, db, urls
from .util import iso, now_pkt, parse_iso

log = logging.getLogger("psx.nccpl")

PAGES = {
    "var": "https://www.nccpl.com.pk/en/market-information/market-information/var-margins",
    "fipi_sector": "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-sector-wise",
    "lipi": "https://www.nccpl.com.pk/en/market-information/fipi-lipi/lipi",
    "home": "https://www.nccpl.com.pk/market-information",
}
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


def num(s):
    """'1,104,132' -> 1104132.0, '(67,398)' -> -67398.0, '' or '-' -> None."""
    t = (s or "").strip().replace(",", "").replace(" ", "")
    if not t or t in ("-", "--", "N/A", "n/a"):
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


def read_tables(html):
    """Every HTML table as {headers: [normalised names], rows: [[cell text]], before: text just before the table}."""
    soup = BeautifulSoup(html or "", "html.parser")
    out = []
    for t in soup.find_all("table"):
        trs = t.find_all("tr")
        if not trs:
            continue
        head = None
        thead = t.find("thead")
        if thead and thead.find_all(["th", "td"]):
            head = [c.get_text(" ", strip=True) for c in thead.find_all(["th", "td"])]
        rows = []
        for tr in trs:
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if not any(cells):
                continue
            if head is None and tr.find("th") and not tr.find("td"):
                head = cells
                continue
            if thead and tr.find_parent("thead"):
                continue
            rows.append(cells)
        if head is None and rows:
            head, rows = rows[0], rows[1:]
        if not head:
            continue
        before = " ".join(x.strip() for x in list(t.find_all_previous(string=True, limit=12))[::-1] if x.strip())[-300:]
        out.append({"headers": [_norm(h) for h in head], "rows": rows, "before": before})
    return out


def classify(headers):
    h = set(headers)
    if "symbol" in h and ("var value" in h or "var" in h) and ("hair cut" in h or "haircut" in h):
        return "var"
    if "client type" in h and ("buy volume" in h or "buy value" in h or "buy value pkr" in h):
        return "fipi_sector" if ("sector name" in h or "sec code" in h) else "fipi"
    if any(x in h for x in ("gross buy", "gross sell")):
        return "lipi"
    return None


def _col(headers, *names):
    for n in names:
        if n in headers:
            return headers.index(n)
    return None


def parse_var(tbl):
    h, out = tbl["headers"], []
    ix = {"date": _col(h, "date"), "symbol": _col(h, "symbol"), "var_value": _col(h, "var value", "var"), "haircut": _col(h, "hair cut", "haircut"),
          "avg26": _col(h, "26week avg", "26 week avg", "26week average"), "acc_qty": _col(h, "acc qty%", "acc qty %", "acc qty"),
          "half_hour": _col(h, "half hour avg rate", "half hourly avg rate", "half hour avg", "half hourly avg"), "free_float": _col(h, "free float")}
    for r in tbl["rows"]:
        get = lambda k: r[ix[k]] if ix[k] is not None and ix[k] < len(r) else ""
        sym = get("symbol").strip().upper()
        d = to_date(get("date"))
        if not sym or not d or not re.fullmatch(r"[A-Z0-9][A-Z0-9\-]{0,19}", sym):
            continue
        out.append({"date": d, "symbol": sym, "var_value": num(get("var_value")), "haircut": num(get("haircut")), "avg26": num(get("avg26")),
                    "acc_qty": num(get("acc_qty")), "half_hour": num(get("half_hour")), "free_float": num(get("free_float"))})
    return out


def _flow_row(kind, r, ix, client, date, guess):
    get = lambda k: r[ix[k]] if ix.get(k) is not None and ix[k] < len(r) else ""
    return {"date": date, "date_guess": int(guess), "kind": kind, "client": client, "sec_code": get("sec_code").strip(), "sector": get("sector").strip(),
            "market": get("market").strip().upper(), "buy_vol": num(get("buy_vol")), "buy_val": num(get("buy_val")), "sell_vol": num(get("sell_vol")),
            "sell_val": num(get("sell_val")), "net_vol": num(get("net_vol")), "net_val": num(get("net_val")), "usd": num(get("usd"))}


def parse_flows(tbl, kind, date, guess):
    h, out = tbl["headers"], []
    if kind == "lipi":
        ix = {"buy_val": _col(h, "gross buy"), "sell_val": _col(h, "gross sell"), "net_val": _col(h, "net buy sell pkr", "net buy sell", "net buy sell rs", "net pkr"),
              "usd": _col(h, "net buy sell usd", "net usd", "usd")}
        first = 0
        for r in tbl["rows"]:
            client = (r[first] if r else "").strip().upper()
            if not client or num(r[first]) is not None:
                continue
            row = _flow_row("lipi", r, ix, client, date, guess)
            row["market"] = "ALL"
            if row["buy_val"] is None and row["sell_val"] is None and row["net_val"] is None:
                continue
            out.append(row)
        return out
    ix = {"client": _col(h, "client type"), "sec_code": _col(h, "sec code"), "sector": _col(h, "sector name"), "market": _col(h, "market type"),
          "buy_vol": _col(h, "buy volume"), "buy_val": _col(h, "buy value pkr", "buy value"), "sell_vol": _col(h, "sell volume"),
          "sell_val": _col(h, "sell value pkr", "sell value"), "net_vol": _col(h, "net volume"), "net_val": _col(h, "net value pkr", "net value"), "usd": _col(h, "usd")}
    client = ""
    for r in tbl["rows"]:
        cell = r[ix["client"]].strip().upper() if ix["client"] is not None and ix["client"] < len(r) else ""
        if cell:
            client = cell                                  # a blank client cell means "same client as the row above"
        row = _flow_row(kind, r, ix, client, date, guess)
        if not client or not row["market"] or (row["buy_val"] is None and row["sell_val"] is None and row["net_val"] is None):
            continue
        out.append(row)
    return out


def find_date(tbl, html_text):
    for src in (tbl.get("before", ""), html_text[:4000]):
        for m in re.finditer(r"(?:date|as on|as of)[^0-9A-Za-z]{0,6}([0-9A-Za-z/\-. ,]{6,24})", src, re.I):
            d = to_date(m.group(1))
            if d:
                return d, False
    for m in re.finditer(r"\b\d{1,2}[-/ ][A-Za-z]{3}[A-Za-z]*[-/ ,]+\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b", tbl.get("before", "")):
        d = to_date(m.group(0))
        if d:
            return d, False
    return now_pkt().date().isoformat(), True


def parse_page(html):
    """{'var': [...], 'flows': [...], 'tables': [kinds found]} from any NCCPL market-information page."""
    out = {"var": [], "flows": [], "tables": []}
    text = BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)
    for tbl in read_tables(html):
        kind = classify(tbl["headers"])
        if not kind:
            continue
        out["tables"].append(kind)
        if kind == "var":
            out["var"] += parse_var(tbl)
        else:
            d, guess = find_date(tbl, text)
            out["flows"] += parse_flows(tbl, kind, d, guess)
    return out


# ---------------- storing ----------------
def save(parsed):
    nv, nf = 0, 0
    with db.tx() as c:
        for r in parsed["var"]:
            c.execute("INSERT OR REPLACE INTO nccpl_var(date,symbol,var_value,haircut,avg26,acc_qty,half_hour,free_float) VALUES(?,?,?,?,?,?,?,?)",
                      (r["date"], r["symbol"], r["var_value"], r["haircut"], r["avg26"], r["acc_qty"], r["half_hour"], r["free_float"]))
            nv += 1
        for r in parsed["flows"]:
            c.execute("INSERT OR REPLACE INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,date_guess) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (r["date"], r["kind"], r["client"], r["sec_code"], r["sector"], r["market"], r["buy_vol"], r["buy_val"], r["sell_vol"], r["sell_val"],
                       r["net_vol"], r["net_val"], r["usd"], r["date_guess"]))
            nf += 1
    return nv, nf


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


def fetch_page(name, engine=None, mode=None):
    """Download one page, keep the raw HTML, read its tables and store them. Returns a summary dict."""
    html = http_get(page_url(name), engine, mode)
    raw = save_raw(name, html)
    parsed = parse_page(html)
    nv, nf = save(parsed)
    return {"page": name, "kb": len(html) // 1024, "tables": parsed["tables"], "var_rows": nv, "flow_rows": nf, "raw": raw}


def fetch_all(pages=None, engine=None, mode=None, progress=None):
    names = list(pages or ("var", "fipi_sector", "lipi"))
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
            done.append(fetch_page(n, engine, mode))
        except Blocked as e:
            stopped = str(e)
            break
        except (FetchError, ValueError) as e:
            failed[n] = str(e)[:200]
        except Exception as e:
            log.exception("nccpl %s", n)
            failed[n] = "unexpected error: " + type(e).__name__
        else:
            r = done[-1]
            if not r["tables"]:
                failed[n] = "page loaded but no recognisable table was found (try the browser mode; the raw page is saved)"
    got_var = sum(d["var_rows"] for d in done)
    got_flow = sum(d["flow_rows"] for d in done)
    ok = bool(done) and not failed and not stopped and (got_var or got_flow) > 0
    msg = f"NCCPL: {got_var} VaR rows and {got_flow} flow rows saved from {len(done)} of {len(names)} pages"
    if failed:
        msg += "; " + "; ".join(f"{k}: {v}" for k, v in failed.items())
    if stopped:
        msg += f". Stopped: {stopped}"
    rec = {"at": iso(), "ok": ok, "message": msg, "done": done, "failed": failed, "stopped": bool(stopped),
           "engine": engine or settings()[0], "mode": mode or settings()[1]}
    db.set_kv("nccpl_last", rec)
    if ok:
        db.set_kv("nccpl_last_ok", iso())
        db.log_event(0, "system", msg)
    return rec


def start_fetch(pages=None):
    with _lock:
        if _state["running"]:
            raise ValueError("A fetch is already running")
        _state.update(running=True, message="Starting...", done=0, total=0)

    def progress(i, n, name):
        with _lock:
            _state.update(done=i, total=n, message=f"Reading {name} ({i + 1} of {n})")

    def work():
        try:
            fetch_all(pages, progress=progress)
        except Exception as e:
            log.exception("nccpl fetch")
            db.set_kv("nccpl_last", {"at": iso(), "ok": False, "message": f"{type(e).__name__}: {e}"[:300], "done": [], "failed": {}, "stopped": False})
        finally:
            with _lock:
                _state.update(running=False, message="")
    threading.Thread(target=work, daemon=True, name="nccpl-fetch").start()
    return {"started": True}


# ---------------- reading it back ----------------
def var_for(symbols=None):
    """{symbol: latest VaR row}. With no symbols: every stock on the newest date."""
    d = db.row("SELECT MAX(date) d FROM nccpl_var")["d"]
    if not d:
        return {}
    rows = db.rows("SELECT * FROM nccpl_var WHERE date=?", (d,))
    want = set(symbols) if symbols else None
    return {r["symbol"]: dict(r) for r in rows if want is None or r["symbol"] in want}


def summary():
    d = db.row("SELECT MAX(date) d, COUNT(DISTINCT date) days FROM nccpl_var")
    top = []
    if d["d"]:
        top = [dict(r) for r in db.rows("SELECT * FROM nccpl_var WHERE date=? AND var_value IS NOT NULL ORDER BY var_value DESC, symbol LIMIT 15", (d["d"],))]
    n = db.row("SELECT COUNT(*) n FROM nccpl_var WHERE date=?", (d["d"],))["n"] if d["d"] else 0
    f = db.row("SELECT MAX(date) d, COUNT(DISTINCT date) days FROM nccpl_flows")
    flows = [dict(r) for r in db.rows("SELECT * FROM nccpl_flows WHERE date=? ORDER BY kind, client, sector, market", (f["d"],))] if f["d"] else []
    return {"var_date": d["d"], "var_days": d["days"], "var_stocks": n, "var_top": top,
            "flow_date": f["d"], "flow_days": f["days"], "flows": flows[:80]}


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
            "running": st["running"], "progress": st, "summary": summary()}


# ---------------- once a day, after the market has closed ----------------
def maybe_daily():
    """Called from the scheduler tick. Fetches the three pages once a day after 17:30 on a weekday, when the option is on."""
    if not db.get_setting("nccpl_daily") or config.demo_mode() or is_blocked():
        return False
    now = now_pkt()
    if now.weekday() >= 5 or (now.hour, now.minute) < (17, 30):
        return False
    if (db.get_kv("nccpl_daily_day", "") or "") == now.date().isoformat():
        return False
    db.set_kv("nccpl_daily_day", now.date().isoformat())           # one try a day, success or not: a failing site must not be hit every minute
    try:
        start_fetch()
    except ValueError:
        return False
    return True
