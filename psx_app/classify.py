"""Risk tiers and Shariah tagging. Index membership is a gate, volatility decides the tier."""
from . import db

SAFE, MEDIUM, HIGH, UNRATED = "SAFE", "MEDIUM", "HIGH", "UNRATED"


def tier_for(vol, in_kse30, in_psxdiv20, in_kse100, low=None, high=None):
    low = db.get_setting("low_vol") if low is None else low
    high = db.get_setting("high_vol") if high is None else high
    if vol is None:
        return UNRATED
    if vol >= high:
        return HIGH
    if vol < low and (in_psxdiv20 or in_kse30):
        return SAFE
    return MEDIUM


def shariah_for(in_kmi30, in_kmiall, kmiall_loaded):
    if in_kmi30 or in_kmiall:
        return "Islamic"
    # Only call a stock "Conventional" if we actually loaded the full KMI list.
    return "Conventional" if kmiall_loaded else "Unverified"
