"""Exact trading charges for a ready-market trade, itemised the way a contract note shows them.

Source for the exchange and government items: the Pakistan Stock Exchange "Schedule of Charges", version updated December 18, 2024
(https://www.psx.com.pk/psx/themes/psx/uploads/Schedule-of-Charges-Updated-as-on-December-18-2024.pdf), Ready Market Trade:

  PSX trading fee        Rs 3.50 per Rs 100,000 of value traded
  PSX regulatory fee     Rs 0.62084 per Rs 100,000, DISCONTINUED from August 29, 2025 (the schedule says so itself)
  SECP levy              Rs 0.65 per Rs 100,000 of value traded
  CVT                    0.00% on purchase value
  Advance tax            0.00% on purchase and sale value, in lieu of brokerage commission
  Sales tax              "the applicable rate as notified", charged on the trading fee (and on the regulatory fee while it applied)

Not set by PSX, so they are Settings: the broker's commission (PSX Regulations: "3p or 0.15% whichever is higher", the broker may charge more),
the sales tax rate (Sindh 15%, applied to the exchange fees and to the broker's commission), and optional CDC / NCCPL charges (default 0).
Capital gains tax is a tax on profit, not a charge on a trade; it is not included.

All amounts are integer paisa. Each item is rounded to the paisa on its own, and the total is the sum of the rounded items."""
from __future__ import annotations

from . import db
from .util import now_pkt

SCHEDULE = {
    "as_of": "December 18, 2024",
    "url": "https://www.psx.com.pk/psx/themes/psx/uploads/Schedule-of-Charges-Updated-as-on-December-18-2024.pdf",
    "trading_fee_per_lakh": 3.50,            # rupees per Rs 100,000 traded
    "regulatory_fee_per_lakh": 0.62084,
    "regulatory_fee_last_day": "2025-08-28",  # discontinued from 2025-08-29
    "secp_levy_per_lakh": 0.65,
    "cvt_pct": 0.0,                          # on purchase value
    "advance_tax_pct": 0.0,                  # on purchase and sale value
}
LAKH = 100_000.0


def _settings():
    return {"brokerage_bps": float(db.get_setting("fee_bps") or 0), "min_per_share": float(db.get_setting("broker_min_per_share") or 0),
            "sales_tax_pct": float(db.get_setting("sales_tax_pct") or 0), "other_bps": float(db.get_setting("other_charges_bps") or 0)}


def compute(side: str, shares: int, price_p: int, date: str | None = None, s: dict | None = None) -> dict:
    """The itemised charges for one trade. side is BUY or SELL (every item applies to both, except CVT which is on purchases only)."""
    s = s or _settings()
    date = date or now_pkt().date().isoformat()
    gross = int(shares) * int(price_p)
    items = []

    def add(key, label, amount, basis):
        a = int(amount + 0.5)                       # round half up, like a contract note
        if a:
            items.append({"key": key, "label": label, "p": a, "basis": basis})
        return a

    brokerage = max(gross * s["brokerage_bps"] / 10000.0, int(shares) * s["min_per_share"] * 100.0) if (s["brokerage_bps"] or s["min_per_share"]) else 0.0
    b = add("brokerage", "Broker commission", brokerage, f"{s['brokerage_bps']:g} bps ({s['brokerage_bps'] / 100:g}%) of value, minimum Rs {s['min_per_share']:g} per share (set by your broker)")
    tf = add("trading_fee", "PSX trading fee", gross * SCHEDULE["trading_fee_per_lakh"] / LAKH, f"Rs {SCHEDULE['trading_fee_per_lakh']} per Rs 100,000 (PSX Schedule of Charges)")
    rf = 0
    if date <= SCHEDULE["regulatory_fee_last_day"]:
        rf = add("regulatory_fee", "PSX regulatory fee", gross * SCHEDULE["regulatory_fee_per_lakh"] / LAKH,
                 f"Rs {SCHEDULE['regulatory_fee_per_lakh']} per Rs 100,000 (discontinued from 29 Aug 2025)")
    add("secp_levy", "SECP levy", gross * SCHEDULE["secp_levy_per_lakh"] / LAKH, f"Rs {SCHEDULE['secp_levy_per_lakh']} per Rs 100,000 (PSX Schedule of Charges)")
    if side == "BUY" and SCHEDULE["cvt_pct"]:
        add("cvt", "Capital value tax", gross * SCHEDULE["cvt_pct"] / 100.0, f"{SCHEDULE['cvt_pct']}% of purchase value")
    if SCHEDULE["advance_tax_pct"]:
        add("advance_tax", "Advance tax", gross * SCHEDULE["advance_tax_pct"] / 100.0, f"{SCHEDULE['advance_tax_pct']}% of value")
    tax = s["sales_tax_pct"]
    if tax:
        add("sales_tax_exchange", "Sales tax on PSX fees", (tf + rf) * tax / 100.0, f"{tax:g}% of the PSX trading fee")
        add("sales_tax_brokerage", "Sales tax on commission", b * tax / 100.0, f"{tax:g}% of the broker commission")
    if s["other_bps"]:
        add("other", "CDC / NCCPL / other", gross * s["other_bps"] / 10000.0, f"{s['other_bps']:g} bps of value (your setting)")
    return {"total_p": sum(i["p"] for i in items), "items": items, "gross_p": gross}


def total(side, shares, price_p, date=None, s=None) -> int:
    return compute(side, shares, price_p, date, s)["total_p"]


def all_in_rate(s: dict | None = None) -> float:
    """Charges as a fraction of the traded value, for quick sizing. Ignores the per-share minimum (see fit_shares)."""
    s = s or _settings()
    tax = s["sales_tax_pct"] / 100.0
    exch = (SCHEDULE["trading_fee_per_lakh"] + SCHEDULE["secp_levy_per_lakh"]) / LAKH
    exch_taxed = SCHEDULE["trading_fee_per_lakh"] / LAKH * tax
    return s["brokerage_bps"] / 10000.0 * (1 + tax) + exch + exch_taxed + s["other_bps"] / 10000.0 + SCHEDULE["cvt_pct"] / 100.0


def all_in_bps(s: dict | None = None) -> float:
    return round(all_in_rate(s) * 10000.0, 4)


def fit_shares(shares: int, price_p: int, cash_p: int) -> int:
    """Lower `shares` until the purchase, charges included, is affordable. The estimate from all_in_rate can be a share too high for cheap stocks."""
    n = max(min(int(shares), int(cash_p // price_p) if price_p else 0), 0)          # never more than the cash buys before charges
    s = _settings()
    while n > 0 and n * price_p + total("BUY", n, price_p, None, s) > cash_p:
        n -= 1
    return n


def max_buy_shares(cash_p: int, price_p: int) -> int:
    if not price_p or cash_p <= 0:
        return 0
    return fit_shares(int(cash_p / (price_p * (1 + all_in_rate()))) + 1, price_p, cash_p)


def schedule_info() -> dict:
    s = _settings()
    return {"schedule": SCHEDULE, "settings": s, "all_in_bps": all_in_bps(s),
            "example": compute("SELL", 1000, 10000, None, s)}                   # 1,000 shares at PKR 100
