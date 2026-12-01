"""Official PSX data portal access: index constituents, EOD history, quotes.

PSX endpoints are undocumented and may change; every parser is header-driven/defensive and
`psx_cli.py selftest` shows what the live site actually returned.
"""
import json
import re
import time
from datetime import datetime
from bs4 import BeautifulSoup
from . import config, db, xmlstore, demo, urls
from .util import iso, now_pkt, age_minutes, safe_symbol

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class PSXError(Exception):
    pass


def _get(url, retries=2):
    import requests
    urls.check_host(url)
    last = None
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            if r.status_code == 200:
                return r.text
            last = f"HTTP {r.status_code}"
            if r.status_code in (404, 400):
                break
        except Exception as e:  # network errors
            last = str(e)
        time.sleep(1.5 * (i + 1))
    raise PSXError(f"{url}: {last}")


# ---------------- parsing ----------------
def _num(txt):
    if txt is None:
        return None
    t = re.sub(r"[^\d.\-]", "", str(txt).replace(",", ""))
    if t in ("", "-", ".", "-."):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def parse_index_html(html):
    """Return [{symbol,name,price,change_pct,volume,ldcp}] from a PSX index/market-watch table."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for table in soup.find_all("table"):
        heads = [th.get_text(" ", strip=True).upper() for th in table.find_all("th")]

        def col(*keys, exclude=()):
            for i, h in enumerate(heads):
                if any(k in h for k in keys) and not any(x in h for x in exclude):
                    return i
            return None

        i_sym = col("SYMBOL")
        i_cur = col("CURRENT", "PRICE", "LAST")
        if i_sym is None or i_cur is None:
            continue
        i_pct = col("CHANGE (%)", "CHANGE %", "% CHANGE", "(%)")
        i_chg = col("CHANGE", exclude=("%",))
        i_vol = col("VOLUME")
        i_ldcp = col("LDCP")
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) <= max(i for i in (i_sym, i_cur) if i is not None):
                continue
            cell = tds[i_sym]
            a = cell.find("a", href=re.compile(r"/company/", re.I))
            if a:
                sym = a["href"].rstrip("/").split("/")[-1].split("?")[0].upper()
            else:
                m = re.match(r"[A-Z0-9][A-Z0-9\-]{0,11}", cell.get_text(" ", strip=True).upper())
                sym = m.group(0) if m else None
            if not sym:
                continue
            price = _num(tds[i_cur].get("data-order") or tds[i_cur].get_text())
            if not price or price <= 0:
                continue
            pct = _num(tds[i_pct].get_text()) if i_pct is not None and i_pct < len(tds) else None
            if pct is None and i_chg is not None and i_ldcp is not None:
                ld = _num(tds[i_ldcp].get_text())
                if ld:
                    pct = (price / ld - 1) * 100
            name = (a.get("title") if a else None) or cell.get("data-title")
            out.append({
                "symbol": sym, "name": name, "price": price, "change_pct": pct,
                "volume": int(_num(tds[i_vol].get_text()) or 0) if i_vol is not None and i_vol < len(tds) else 0,
                "ldcp": _num(tds[i_ldcp].get_text()) if i_ldcp is not None and i_ldcp < len(tds) else None,
            })
        if out:
            break
    return out


MONTHS = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10,
          "NOV": 11, "DEC": 12}


def parse_summary(text):
    """Parse PSX 'Market Summary (Closing)' text.

    Line format: DDMMMYYYY|SYMBOL|sector|Name|open|high|low|close|volume|ldcp|||
    Futures/odd rows (symbol contains '-') and rows without a close price are skipped.
    """
    rows = []
    for line in text.splitlines():
        p = line.split("|")
        if len(p) < 10:
            continue
        sym = p[1].strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{1,12}", sym):
            continue
        try:
            d = p[0].strip().upper()
            iso_d = f"{int(d[5:]):04d}-{MONTHS[d[2:5]]:02d}-{int(d[:2]):02d}"
            close = float(p[7])
            if close <= 0:
                continue
            rows.append({"d": iso_d, "symbol": sym, "sector": p[2].strip(), "name": p[3].strip(),
                         "open": _num(p[4]), "high": _num(p[5]), "low": _num(p[6]), "close": close,
                         "volume": int(float(p[8] or 0)), "ldcp": _num(p[9])})
        except (ValueError, KeyError, IndexError):
            continue
    return rows


# ---------------- fetchers ----------------
def fetch_index(code):
    if config.demo_mode():
        return demo.index_rows(code)
    rows = parse_index_html(_get(urls.build("psx_index", code=code)))
    if not rows:
        raise PSXError(f"No constituents parsed from index {code}")
    return rows


def fetch_market_watch():
    if config.demo_mode():
        return demo.index_rows("KSE100")
    rows = parse_index_html(_get(urls.build("psx_screener")))
    if not rows:
        raise PSXError("No rows parsed from the screener page")
    return rows


def fetch_summary(date_iso):
    """Download PSX's official closing market summary for one date. Returns rows, or None if no such file
    (weekend/holiday/not yet published). The files are public downloads linked from the PSX Downloads page."""
    if config.demo_mode():
        return None
    import io
    import zipfile
    import requests
    url = urls.build("psx_summary", date=date_iso)
    urls.check_host(url)
    last = None
    for i in range(3):
        try:
            r = requests.get(url, headers={**HEADERS, "Accept": "*/*"}, timeout=40)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                try:
                    z = zipfile.ZipFile(io.BytesIO(r.content))
                except zipfile.BadZipFile:
                    return None            # an HTML "not found" page
                rows = parse_summary(z.read(z.namelist()[0]).decode("latin-1"))
                return rows or None
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = str(e)
        time.sleep(1.5 * (i + 1))
    raise PSXError(f"{url}: {last}")


_name_cache = {}


def parse_company_name(soup, symbol=None):
    """Company name from a PSX company page. The title reads "DINT - Stock quote for Din Textile Mills Limited - Pakistan Stock
    Exchange", so splitting it at the first dash would give the symbol back as the "name"; read the real name instead."""
    name = None
    el = soup.select_one(".quote__name") or soup.find(class_=re.compile(r"company.*(name|title)|profile.*title", re.I))
    if el:
        name = el.get_text(" ", strip=True)
    if not name and soup.title:
        t = soup.title.get_text(" ", strip=True)
        m = re.search(r"Stock quote for (.+?)\s+[-–|]\s+Pakistan", t)
        name = m.group(1).strip() if m else re.split(r"\s[|\-–]\s", t)[0].strip()
    if not name or (symbol and name.upper() == symbol.upper()) or len(name) > 120:
        return None
    return name


def company_name(symbol):
    """Best-effort company name from the PSX company page (used for Investing.com matching)."""
    row = db.row("SELECT name FROM companies WHERE symbol=?", (symbol,))
    if row and row["name"]:
        return row["name"]
    if config.demo_mode():
        return f"Demo Company {symbol[3:]} Ltd"
    if symbol in _name_cache:
        return _name_cache[symbol]
    try:
        soup = BeautifulSoup(_get(urls.build("psx_company", symbol=safe_symbol(symbol))), "html.parser")
        name = parse_company_name(soup, symbol)
    except Exception:
        name = None
    _name_cache[symbol] = name
    if name:
        with db.tx() as c:
            c.execute("UPDATE companies SET name=? WHERE symbol=? AND (name IS NULL OR name='')", (name, symbol))
    return name
