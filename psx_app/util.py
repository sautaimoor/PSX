"""Money helpers. All money is stored as integer paisa (1 PKR = 100 paisa)."""
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from . import config


def to_p(x) -> int:
    return int((Decimal(str(x)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def pkr(p) -> float:
    return round(p / 100.0, 2) if p is not None else None


def fmt(p) -> str:
    return f"{(p or 0) / 100:,.2f}"


def now_pkt() -> datetime:
    return datetime.now(config.TZ)


def iso(dt=None) -> str:
    return (dt or now_pkt()).isoformat(timespec="seconds")


def parse_iso(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def age_minutes(s):
    d = parse_iso(s) if s else None
    if not d:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=config.TZ)
    return (now_pkt() - d).total_seconds() / 60.0


def safe_symbol(s: str) -> str:
    s = (s or "").strip().upper()
    import re
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9\-]{0,11}", s):
        raise ValueError(f"Invalid symbol: {s!r}")
    return s
