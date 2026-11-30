"""PSX trading-hours helper (PKT). Windows and holidays come from settings."""
from datetime import datetime, time
from . import db
from .util import now_pkt


def _t(s):
    h, m = s.split(":")
    return time(int(h), int(m))


def is_open(now: datetime = None) -> bool:
    now = now or now_pkt()
    if now.strftime("%Y-%m-%d") in (db.get_setting("holidays") or []):
        return False
    wins = (db.get_setting("market_windows") or {}).get(str(now.weekday()), [])
    t = now.time()
    return any(_t(a) <= t <= _t(b) for a, b in wins)
