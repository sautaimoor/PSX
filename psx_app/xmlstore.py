"""XML persistence for price history, Investing.com signal snapshots, news and caches.

History is stored in data/history/<SYMBOL>.xml so indicators keep working when the PSX
timeseries API is unavailable, and so we accumulate our own daily bars over time.
"""
import os
import re
import xml.etree.ElementTree as ET
from . import config
from .util import iso, safe_symbol

MAX_BARS = 800
MAX_SNAPS = 300


def _write(path, root):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    ET.ElementTree(root).write(tmp, encoding="utf-8", xml_declaration=True)
    os.replace(tmp, path)


def _read(path):
    try:
        return ET.parse(path).getroot()
    except (FileNotFoundError, ET.ParseError):
        return None


# ---------------- price history ----------------
def _hpath(symbol):
    return config.HISTORY_DIR / f"{safe_symbol(symbol)}.xml"


def _bar_attrs(b):
    attrs = {"d": b["d"], "c": repr(float(b["c"])), "v": str(int(b.get("v") or 0)),
             "provisional": "1" if b.get("provisional") else "0"}
    for k in ("o", "h", "l"):
        val = b.get(k)
        if val is not None:
            try:
                f = float(val)
                if f > 0:
                    attrs[k] = repr(f)
            except (TypeError, ValueError):
                pass
    return attrs


def load_history(symbol):
    """Return (bars, meta). bars: [{'d','c','v','provisional', optional 'o','h','l'}] sorted ascending."""
    root = _read(_hpath(symbol))
    if root is None:
        return [], {}
    bars = []
    for b in root.findall("bar"):
        try:
            row = {"d": b.get("d"), "c": float(b.get("c")), "v": int(float(b.get("v") or 0)),
                   "provisional": b.get("provisional") == "1"}
            for k in ("o", "h", "l"):
                raw = b.get(k)
                if raw is not None:
                    f = float(raw)
                    if f > 0:
                        row[k] = f
            bars.append(row)
        except (TypeError, ValueError):
            continue
    bars.sort(key=lambda x: x["d"])
    return bars, dict(root.attrib)


def save_history(symbol, bars, source, eod_fetched=False):
    old_bars, meta = load_history(symbol)
    bars = sorted(bars, key=lambda x: x["d"])[-MAX_BARS:]
    root = ET.Element("history", symbol=safe_symbol(symbol), source=source, updated=iso(),
                      eod_updated=iso() if eod_fetched else meta.get("eod_updated", ""))
    for b in bars:
        ET.SubElement(root, "bar", **_bar_attrs(b))
    _write(_hpath(symbol), root)


def upsert_bar(symbol, date, close, volume=None, open_=None, high=None, low=None):
    """Record a live price as today's provisional bar (builds our own history over time)."""
    bars, meta = load_history(symbol)
    close_f = float(close)
    for b in bars:
        if b["d"] == date:
            if not b["provisional"]:
                return False  # a final EOD bar already exists; don't overwrite
            b["c"] = close_f
            if volume:
                b["v"] = int(volume)
            if open_ is not None and float(open_) > 0:
                b["o"] = float(open_)
            elif "o" not in b:
                b["o"] = close_f
            if high is not None and float(high) > 0:
                b["h"] = max(float(high), b.get("h", close_f), close_f)
            else:
                b["h"] = max(b.get("h", close_f), close_f)
            if low is not None and float(low) > 0:
                b["l"] = min(float(low), b.get("l", close_f), close_f)
            else:
                b["l"] = min(b.get("l", close_f), close_f)
            break
    else:
        nb = {"d": date, "c": close_f, "v": int(volume or 0), "provisional": True}
        if open_ is not None and float(open_) > 0:
            nb["o"] = float(open_)
        if high is not None and float(high) > 0:
            nb["h"] = max(float(high), close_f)
        if low is not None and float(low) > 0:
            nb["l"] = min(float(low), close_f)
        bars.append(nb)
    root = ET.Element("history", symbol=safe_symbol(symbol), source=meta.get("source", "live-quotes"),
                      updated=iso(), eod_updated=meta.get("eod_updated", ""))
    for b in sorted(bars, key=lambda x: x["d"])[-MAX_BARS:]:
        ET.SubElement(root, "bar", **_bar_attrs(b))
    _write(_hpath(symbol), root)
    return True


# ---------------- Investing.com signal snapshots ----------------
def save_signal_snapshot(symbol, sig):
    path = config.SIGNAL_DIR / f"{safe_symbol(symbol)}.xml"
    root = _read(path)
    if root is None:
        root = ET.Element("signals", symbol=safe_symbol(symbol))
    snaps = root.findall("snap")
    for old in snaps[:max(0, len(snaps) - (MAX_SNAPS - 1))]:
        root.remove(old)
    ET.SubElement(root, "snap", ts=iso(), source=str(sig.get("source", "")), verdict=str(sig.get("verdict", "")),
                  rsi=str(sig.get("rsi", "")), macd=str(sig.get("macd", "")),
                  ma_buy=str(sig.get("ma_buy", "")), ma_sell=str(sig.get("ma_sell", "")))
    _write(path, root)


# ---------------- news ----------------
def save_news(symbol, items):
    root = ET.Element("news", symbol=safe_symbol(symbol), fetched=iso())
    for it in items[:15]:
        e = ET.SubElement(root, "item", date=str(it.get("date", "")), url=str(it.get("url", "")))
        e.text = str(it.get("title", ""))
    _write(config.NEWS_DIR / f"{safe_symbol(symbol)}.xml", root)


def load_news(symbol):
    root = _read(config.NEWS_DIR / f"{safe_symbol(symbol)}.xml")
    if root is None:
        return [], None
    return [{"title": e.text or "", "url": e.get("url", ""), "date": e.get("date", "")}
            for e in root.findall("item")], root.get("fetched")


# ---------------- generic name/slug pair cache ----------------
def save_pairs(name, pairs):
    root = ET.Element("pairs", name=name, fetched=iso())
    for a, b in pairs:
        ET.SubElement(root, "p", a=a, b=b)
    _write(config.CACHE_DIR / f"{re.sub(r'[^a-z0-9_-]', '_', name.lower())}.xml", root)


def load_pairs(name):
    root = _read(config.CACHE_DIR / f"{re.sub(r'[^a-z0-9_-]', '_', name.lower())}.xml")
    if root is None:
        return [], None
    return [(p.get("a"), p.get("b")) for p in root.findall("p")], root.get("fetched")
