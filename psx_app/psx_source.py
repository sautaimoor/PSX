"""Official PSX data portal access: index constituents, EOD history, quotes.

PSX endpoints are undocumented and may change; every parser is header-driven/defensive and
`psx_cli.py selftest` shows what the live site actually returned.
"""
import json
import logging
import re
import time
from datetime import datetime
from bs4 import BeautifulSoup
from . import config, db, xmlstore, demo, urls
from .util import iso, now_pkt, age_minutes, safe_symbol

log = logging.getLogger(__name__)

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


def _eod_date(ts):
    """A PSX time-series stamp (epoch seconds or milliseconds, or a date text) as a YYYY-MM-DD Pakistan date, or None."""
    if ts is None or isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)) or (isinstance(ts, str) and re.fullmatch(r"\d{9,13}(\.\d+)?", ts.strip())):
        v = float(ts)
        if v > 1e11:
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, config.TZ).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    t = str(ts).strip()[:32]
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%m-%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_eod(payload):
    """Daily bars from the PSX data portal's `timeseries/eod/<SYMBOL>` answer, oldest first: [{d, c, v, o, h, l}] (o, h, l only when the row has them).

    The portal answers {"status":1,"message":"","data":[[epoch, close, volume, open], ...]} (newest first). Rows given as objects
    ({"date"|"time"|"timestamp", "close"|"c", "volume"|"v", "open"|"o", "high"|"h", "low"|"l"}) are read too, so a small change on the
    portal's side does not stop the backfill. Rows without a date or a positive close are skipped."""
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError:
            raise PSXError("The PSX history answer is not JSON")
    data = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(data, dict):
        data = data.get("rows") or data.get("data") or []
    if not isinstance(data, list):
        raise PSXError("The PSX history answer has no data list")
    out = {}
    for row in data:
        d = c = v = o = h = l = None
        if isinstance(row, (list, tuple)):
            d = _eod_date(row[0]) if row else None
            c = _num(row[1]) if len(row) > 1 else None
            v = _num(row[2]) if len(row) > 2 else None
            o = _num(row[3]) if len(row) > 3 else None
        elif isinstance(row, dict):
            g = lambda *ks: next((row[k] for k in ks if row.get(k) is not None), None)
            d = _eod_date(g("date", "time", "timestamp", "ts", "d"))
            c, v, o = _num(g("close", "c", "price")), _num(g("volume", "v", "vol")), _num(g("open", "o"))
            h, l = _num(g("high", "h")), _num(g("low", "l"))
        if not d or not c or c <= 0:
            continue
        bar = {"d": d, "c": float(c), "v": int(v or 0)}
        for k, val in (("o", o), ("h", h), ("l", l)):
            if val and val > 0:
                bar[k] = float(val)
        out[d] = bar
    return [out[k] for k in sorted(out)]


def fetch_eod(symbol):
    """A stock's whole daily history from the PSX data portal (one request). Raises PSXError when it cannot be read."""
    symbol = safe_symbol(symbol)
    if config.demo_mode():
        return demo.eod(symbol)
    bars = parse_eod(_get(urls.build("psx_eod", symbol=symbol)))
    if not bars:
        raise PSXError(f"{symbol}: the PSX portal returned no daily history")
    return bars


def _last_tick(payload):
    """(epoch, value) of the newest row of an intraday answer ({"data": [[epoch, price, volume], ...]}, newest first as a rule; the epoch decides)."""
    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    data = payload.get("data") if isinstance(payload, dict) else payload
    best = None
    for row in data or []:
        try:
            ts, v = (row[0], row[1]) if isinstance(row, (list, tuple)) else (row.get("timestamp") or row.get("time"), row.get("price") or row.get("close") or row.get("value"))
            ts, v = float(ts), float(v)
        except (TypeError, ValueError, AttributeError, IndexError):
            continue
        if v > 0 and (best is None or ts > best[0]):
            best = (ts, v)
    return best


_panels = {"at": 0.0, "data": {}, "fail_at": 0.0, "fail": ""}


def parse_index_panels(html):
    """{panel name: {"last", "change", "change_pct", "prev_close", "asof", "asof_text"}} from the data portal home page. Every index has a panel
    (<div class="marketIndices__details" data-name="PSXDIV20" data-date="2026-12-04 16:50:00">) with the level in an h1 and the change as "408.91 (0.51%)"
    (a minus sign when it fell). The panel holds no history, only the latest level."""
    out = {}
    soup = BeautifulSoup(html or "", "html.parser")
    for pnl in soup.select(".marketIndices__details[data-name]"):
        h1 = pnl.select_one(".marketIndices__price")
        if not h1:
            continue
        chg = h1.select_one(".marketIndices__change")
        chg_txt = chg.get_text(" ", strip=True) if chg else ""
        if chg:
            chg.extract()                                              # what is left of the h1 is the level
        last = _num(h1.get_text(strip=True))
        if not last:
            continue
        m = re.search(r"\(\s*([+-]?[\d.,]+)\s*%\s*\)", chg_txt)
        pct = _num(m.group(1)) if m else None
        amt = _num(re.sub(r"\(.*", "", chg_txt))
        if pct is not None and amt is not None and "neg" in " ".join(chg.get("class", [])) and pct > 0:
            pct, amt = -pct, -abs(amt)                                 # a falling index whose text lost its minus sign
        prev = None
        for it in pnl.select(".stats_item"):
            lab = it.get_text(" ", strip=True)
            if lab.lower().startswith("previous close"):
                prev = _num(lab[len("previous close"):])
        asof = (pnl.get("data-date") or "").strip() or None
        dt = pnl.select_one(".marketIndices__date")
        out[pnl["data-name"].strip().upper()] = {"last": last, "change": amt, "change_pct": pct, "prev_close": prev, "asof": asof,
                                                 "asof_text": dt.get_text(" ", strip=True) if dt else None}
    return out


def fetch_index_panels(max_age=60):
    """The portal home page's index panels, read at most once a minute (all six cards share one request). Raises PSXError when none can be read."""
    if _panels["data"] and time.time() - _panels["at"] < max_age:
        return _panels["data"]
    if time.time() - _panels["fail_at"] < max_age:                    # it just failed: do not make six cards wait for it six times
        raise PSXError(_panels["fail"])
    try:
        data = parse_index_panels(_get(urls.build("psx_home"), retries=1))
        if not data:
            raise PSXError("the PSX data portal home page showed no index panels")
    except Exception as e:
        _panels.update(fail_at=time.time(), fail=str(e)[:160])
        raise
    _panels.update(at=time.time(), data=data)
    return data


def fetch_index_value(code):
    """{"last", "change_pct", "asof"} of a PSX index (PSXDIV20, KSE100, ...). First the home page panel (level, change and its own time stamp), then,
    if that cannot be read, the intraday time series of the portal with the change against the latest earlier daily close.
    Raises PSXError when nothing can be read."""
    code = safe_symbol(code)
    try:
        pnl = fetch_index_panels().get(code)
        if pnl:
            pct = pnl["change_pct"]
            if pct is None and pnl.get("prev_close"):
                pct = round((pnl["last"] / pnl["prev_close"] - 1) * 100, 2)
            return {"last": round(pnl["last"], 2), "change_pct": pct, "asof": pnl.get("asof_text") or pnl.get("asof")}
    except Exception as e:
        log.warning("PSX home page index panel %s: %s", code, e)
    last = None
    try:
        t = _last_tick(_get(urls.build("psx_int", symbol=code), retries=1))
        last = t[1] if t else None
    except Exception:
        last = None
    try:
        daily = parse_eod(_get(urls.build("psx_eod", symbol=code), retries=1))
    except Exception:
        daily = []
    if last is None and not daily:
        raise PSXError(f"{code}: the PSX portal returned no index value")
    today = datetime.now(config.TZ).date().isoformat()
    if last is None:
        last, prev = daily[-1]["c"], (daily[-2]["c"] if len(daily) > 1 else None)
    else:
        earlier = [b for b in daily if b["d"] < today]
        prev = earlier[-1]["c"] if earlier else None
    return {"last": round(last, 2), "change_pct": round((last / prev - 1) * 100, 2) if prev else None, "asof": None}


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
