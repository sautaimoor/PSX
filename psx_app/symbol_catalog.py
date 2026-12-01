"""Catalog of PSX symbol -> Investing.com page. The two sites use different codes for many companies (DINT is DNTX there),
so what is known is written down, survives a database reset, and can be exported, edited and imported.

Two files: psx_app/symbol_catalog.json (curated, shipped with the app) and data/symbol_catalog.json (learned on this
computer: pages you set yourself and pages the app confirmed by company name). The learned file wins."""
import json
import os
import re
import threading
from pathlib import Path
from . import config
from .util import iso, safe_symbol

SHIPPED = Path(__file__).with_name("symbol_catalog.json")
SLUG_RE = re.compile(r"[a-z0-9\-_.]{2,80}")
_lock = threading.Lock()


def _learned_path():
    return config.DATA_DIR / "symbol_catalog.json"


def _read(path):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and not k.startswith("_") and SLUG_RE.fullmatch(str(v.get("slug", "")))}


def entries():
    """{symbol: {slug, ticker, name, source, updated}} with learned entries replacing shipped ones."""
    out = {k: {**v, "source": "shipped"} for k, v in _read(SHIPPED).items()}
    for k, v in _read(_learned_path()).items():
        out[k] = {**v, "source": v.get("source") or "learned"}
    return out


def get(symbol):
    return entries().get(safe_symbol(symbol))


def remember(symbol, slug, ticker=None, name=None, source="verified"):
    """Save a page that was set by hand or confirmed against the company name. Never raises: the catalog must not break trading."""
    try:
        symbol = safe_symbol(symbol)
        if not SLUG_RE.fullmatch(slug or ""):
            return
        with _lock:
            path = _learned_path()
            cur = _read(path)
            old = cur.get(symbol, {})
            if source == "verified" and old.get("source") == "manual" and old.get("slug") != slug:
                return                                                                # a hand-set page is not replaced by an automatic one
            new = {"slug": slug, "ticker": ticker or old.get("ticker") or "", "name": name or old.get("name") or "",
                   "source": source, "updated": iso()}
            if old and {k: old.get(k) for k in ("slug", "ticker", "name", "source")} == {k: new[k] for k in ("slug", "ticker", "name", "source")}:
                return
            cur[symbol] = new
            _write(path, cur)
    except Exception:
        pass


def forget(symbol):
    try:
        symbol = safe_symbol(symbol)
        with _lock:
            cur = _read(_learned_path())
            if symbol in cur:
                del cur[symbol]
                _write(_learned_path(), cur)
    except Exception:
        pass


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(dict(sorted(data.items())), indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def export_text():
    """All entries as a JSON text in the same format the files use (for download, editing and import)."""
    return json.dumps({k: {f: v.get(f, "") for f in ("slug", "ticker", "name")} for k, v in sorted(entries().items())},
                      indent=1, ensure_ascii=False)


def parse_import(text):
    """Validate an imported catalog text. Returns {symbol: {slug, ticker, name}}; raises ValueError naming the first bad entry."""
    try:
        raw = json.loads(text)
    except ValueError:
        raise ValueError("This is not a valid catalog file (JSON expected)")
    if not isinstance(raw, dict):
        raise ValueError("A catalog is an object like {\"DINT\": {\"slug\": \"din-textile\"}}")
    out = {}
    for k, v in raw.items():
        if str(k).startswith("_"):
            continue
        sym = safe_symbol(k)
        slug = (v.get("slug") if isinstance(v, dict) else v) or ""
        slug = re.sub(r"-(technical|news)$", "", re.sub(r"^https?://[^/]+/equities/", "", str(slug).strip().strip("/")))
        if not SLUG_RE.fullmatch(slug):
            raise ValueError(f"{sym}: '{slug}' is not an Investing.com page name like 'din-textile'")
        d = v if isinstance(v, dict) else {}
        out[sym] = {"slug": slug, "ticker": str(d.get("ticker") or "")[:12], "name": str(d.get("name") or "")[:120]}
    if len(out) > 3000:
        raise ValueError("Too many entries")
    return out
