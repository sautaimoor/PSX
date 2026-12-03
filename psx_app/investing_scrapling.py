"""Optional second engine for reading Investing.com pages, built on Scrapling (https://github.com/D4Vinci/Scrapling).

It only replaces how a page is downloaded. Everything after that is the same code as the built-in engine: the address
check, the 3-6 second pause between requests, the pause when Investing.com says no (HTTP 403/429 or a challenge page),
the parsers, the signal cache and the symbol mapping. So the built-in engine stays the default and nothing changes
until you choose "Scrapling" in the Investing.com engine panel.

Two download modes:
  http     Scrapling's Fetcher: a plain request that looks like Chrome. Fast and light. (It uses curl_cffi, like the built-in engine.)
  browser  Scrapling's StealthyFetcher: opens a real hidden browser, so pages that need JavaScript to show their data work.
           Slower, uses more memory, and needs a one-off browser download: run `scrapling install` after installing.

It never tries to solve or get around a challenge page. If Investing.com shows one, the request is treated as blocked and
the app pauses its Investing.com requests for an hour, exactly as the built-in engine does.

Scrapling needs Python 3.10 or newer and is not installed by default:  pip install "scrapling[fetchers]"
"""
import logging
import sys

MIN_PY = (3, 10)
MODES = ("http", "browser")
TIMEOUT_S = 30
INSTALL_HINT = 'pip install "scrapling[fetchers]"   (Python 3.10 or newer)'


class EngineError(Exception):
    """The engine cannot download the page (not installed, browser missing, network...). The text is safe to show."""


def _import_fetchers():
    if sys.version_info < MIN_PY:
        raise EngineError("Scrapling needs Python %d.%d or newer, and this app runs on Python %d.%d. Keep the built-in engine, "
                          "or start the app with a newer Python" % (MIN_PY + sys.version_info[:2]))
    try:
        from scrapling import fetchers
    except ImportError:
        raise EngineError("Scrapling is not installed. Install it with: " + INSTALL_HINT)
    logging.getLogger("scrapling").setLevel(logging.WARNING)           # it logs one INFO line per request
    return fetchers


def version():
    try:
        from importlib.metadata import version as v
        return v("scrapling")
    except Exception:
        return None


def available(mode="http"):
    """(ok, reason). The reason is shown to the user when ok is False."""
    if mode not in MODES:
        return False, "Unknown mode " + str(mode)
    try:
        f = _import_fetchers()
    except EngineError as e:
        return False, str(e)
    if mode == "browser" and not hasattr(f, "StealthyFetcher"):
        return False, "This Scrapling version has no browser fetcher. Update it: pip install -U \"scrapling[fetchers]\""
    return True, ""


def _decode(page):
    body = getattr(page, "body", None)
    if isinstance(body, (bytes, bytearray)) and body:
        try:
            return bytes(body).decode(getattr(page, "encoding", None) or "utf-8", errors="replace")
        except LookupError:
            return bytes(body).decode("utf-8", errors="replace")
    if isinstance(body, str) and body:
        return body
    return str(getattr(page, "html_content", "") or "")


def fetch(url, mode="http"):
    """Download one page. Returns (status_code, html_text). Raises EngineError when it cannot be downloaded at all."""
    if mode not in MODES:
        raise EngineError("Unknown Scrapling mode: " + str(mode))
    f = _import_fetchers()
    try:
        if mode == "http":
            page = f.Fetcher.get(url, impersonate="chrome", timeout=TIMEOUT_S, retries=1, stealthy_headers=True,
                                 headers={"Accept-Language": "en-US,en;q=0.9"})
        else:
            if not hasattr(f, "StealthyFetcher"):
                raise EngineError("This Scrapling version has no browser fetcher")
            page = f.StealthyFetcher.fetch(url, headless=True, network_idle=True, timeout=TIMEOUT_S * 1000 + 15000,
                                           solve_cloudflare=False)       # on purpose: a challenge page means "blocked", we stop
    except EngineError:
        raise
    except Exception as e:                                               # Scrapling and Playwright raise many kinds of errors
        msg = str(e)
        if mode == "browser" and ("Executable doesn't exist" in msg or "playwright install" in msg.lower() or "scrapling install" in msg.lower()):
            raise EngineError("The browser for Scrapling is not downloaded yet. Run once:  scrapling install")
        raise EngineError(f"{type(e).__name__}: {msg[:200]}")
    try:
        status = int(getattr(page, "status", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if not status:
        raise EngineError("Scrapling returned no HTTP status")
    return status, _decode(page)
