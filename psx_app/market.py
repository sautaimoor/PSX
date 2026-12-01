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


def next_open(now: datetime = None):
    """Start of the next trading window after `now` (None if none within 10 days)."""
    from datetime import timedelta
    now = now or now_pkt()
    hol = db.get_setting("holidays") or []
    wins_by_day = db.get_setting("market_windows") or {}
    for d in range(0, 10):
        day = now + timedelta(days=d)
        if day.strftime("%Y-%m-%d") in hol:
            continue
        for a, _b in wins_by_day.get(str(day.weekday()), []):
            start = day.replace(hour=_t(a).hour, minute=_t(a).minute, second=0, microsecond=0)
            if start > now:
                return start
    return None
