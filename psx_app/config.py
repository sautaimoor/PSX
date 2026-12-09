"""Paths, constants and default settings."""
import os
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(os.environ.get("PSX_HOME") or Path(__file__).resolve().parent.parent)
DATA_DIR = BASE / "data"
HISTORY_DIR = DATA_DIR / "history"
SIGNAL_DIR = DATA_DIR / "signals"
NEWS_DIR = DATA_DIR / "news"
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = BASE / "psx_autopilot.db"
TZ = ZoneInfo("Asia/Karachi")


def demo_mode() -> bool:
    """Read at call time so tests and the CLI can switch it on."""
    return os.environ.get("PSX_DEMO") == "1"


PSX_BASE = "https://dps.psx.com.pk"
INVESTING_BASE = "https://www.investing.com"

# PSX index pages used for discovery. KMI all-shares code is configurable (setting kmi_all_code).
CORE_INDICES = [
    ("KSE100", "in_kse100"),
    ("KSE30", "in_kse30"),
    ("KMI30", "in_kmi30"),
    ("PSXDIV20", "in_psxdiv20"),
]
KMI_ALL_CANDIDATES = ["KMIALLSHR", "KMIALL", "KMIAS"]

# Macro strip (spec 2.1): label, PSX index code (or None), Investing.com source id (see urls.py)
MACRO_INDICES = [
    ("KSE-100", "KSE100", "inv_idx_kse100"),
    ("KSE-30", "KSE30", "inv_idx_kse30"),
    ("KMI-30", "KMI30", "inv_idx_kmi30"),
    ("KSE All Share", None, "inv_idx_ksi"),
    ("KMI All Shares", None, "inv_idx_kmiall"),
    ("PSX Div 20", "PSXDIV20", None),
]

# The data portal home page names its index panels like this (data-name="..."); the card label -> panel name
PORTAL_INDEX = {"KSE-100": "KSE100", "KSE-30": "KSE30", "KMI-30": "KMI30", "KSE All Share": "ALLSHR", "KMI All Shares": "KMIALLSHR", "PSX Div 20": "PSXDIV20"}

# Known-good example given in the requirements (a seed, not a stock list).

DEFAULT_SETTINGS = {
    "push_enabled": True,       # send phone push notifications (needs data/firebase-service-account.json and a registered phone)
    "waha_url": "",
    "waha_session": "default",
    "waha_api_key": "",
    "waha_number": "",
    "waha_group_id": "",        # e.g. 120363012345678901@g.us (the WAHA WhatsApp account must be a member)
    "waha_group_name": "",
    "waha_recipients": [],      # [{id, kind, label, enabled}] - managed in Autopilot & WAHA Settings
    "fee_bps": 15,              # broker commission per side, basis points (0.15%); the PSX charges are added exactly, see charges.py
    "broker_min_per_share": 0.03,   # PKR; PSX Regulations: broker commission is "3p or 0.15% whichever is higher"
    "sales_tax_pct": 15.0,      # Sindh sales tax on services, charged on the PSX trading fee and on the broker commission
    "other_charges_bps": 0.0,   # optional: CDC / NCCPL and other charges, basis points of trade value
    "low_vol": 1.5,             # daily % stdev below this => low volatility
    "high_vol": 2.5,            # daily % stdev at/above this => high risk
    "vol_window": 90,           # trading days used for volatility
    "history_days": 300,        # calendar days of PSX daily files to keep (about 205 trading days, enough for MA200)
    "backfill_bars": 400,       # most daily bars the PSX history backfill keeps per stock (250-780; Score Lab and Asad run from 120)
    "backfill_auto": True,      # once a day, fetch the full history of stocks that have fewer than 200 stored days
    "signal_ttl_min": 50,       # reuse an Investing.com verdict younger than this
    "buy_signal_max_age_min": 180,
    "signal_source": "auto",    # "auto" (Investing.com if available, else PSX algorithm), "psx" (local only), "investing" (strict)
    "show_investing_warnings": False,  # keep Investing.com rate-limit/missing warnings off the website unless enabled in Settings
    "cooldown_days": 2,         # no autopilot re-buy after an automated sell
    "nccpl_engine": "scrapling",  # how NCCPL pages are downloaded: "scrapling" (default) or "builtin"
    "nccpl_mode": "http",       # Scrapling mode: "http" (plain request) or "browser" (hidden browser, for pages filled in by JavaScript)
    "nccpl_inbox_dir": "",      # folder where another program drops the daily NCCPL XML files; blank = data/nccpl_inbox
    "nccpl_scan_times": "08:45",         # Daily morning scan time(s) (Pakistan time) at which the inbox folder is scanned, besides on app start and the button
    "nccpl_latest_only": True,           # Pick only the latest matching NCCPL XML file on scheduled scans (ordered by filename date then mtime)
    "nccpl_daily": False,       # save the NCCPL VaR margins and investor flows once a day after the market closes (switch on once the page reads correctly)
    "nccpl_urls": {},           # optional address overrides: {"var": "https://www.nccpl.com.pk/..."}
    "loss_cooldown_days": 5,    # trading days (weekends and holidays skipped) before an automated sale at a loss can be bought again; 0 = same as cooldown_days
    "review_days": 180,         # long-term WhatsApp review
    "universe": "indices",      # "indices" (index constituents) or "all" (whole market watch)
    "kmi_all_code": "KMIALLSHR",
    "quote_refresh_sec": 300,
    "psx_delay_sec": 0.25,
    "investing_engine": "builtin",       # builtin (curl_cffi) or scrapling (optional, see the Investing.com engine panel)
    "investing_engine_mode": "http",     # scrapling only: http or browser
    "investing_delay_min": 3.0,
    "investing_delay_max": 6.0,
    # weekday (0=Mon) -> [[start, end], ...] in PKT. Edit in Settings if PSX changes timings.
    "market_windows": {
        "0": [["09:15", "15:30"]], "1": [["09:15", "15:30"]], "2": [["09:15", "15:30"]],
        "3": [["09:15", "15:30"]],
        "4": [["09:15", "12:00"], ["14:30", "16:30"]],
        "5": [], "6": [],
    },
    "holidays": [],             # ["2026-12-25", ...]
    # 3 scheduled WhatsApp messages per trading day (Morning, Midday update, Day-End + summary)
    "whatsapp_scheduled_only": True,   # mute per-cycle autopilot, watchlist, price-order & review WhatsApp spam; send only the 3 scheduled messages
    "digest_start_on": True,
    "digest_mid_on": True,
    "digest_end_on": True,
    "digest_start_time": "09:30",
    "digest_mid_time": "12:30",
    "digest_end_time": "15:30",
    # Gemini AI autonomous portfolio manager (runs 6x/day PKT on trading days)
    "gemini_api_key": "",
    "gemini_model": "gemini-3.5-flash-lite",
    "gemini_schedule": "09:30,10:30,11:30,12:30,14:00,15:15",
    "url_overrides": {},        # edited from the URL Manager page
}
