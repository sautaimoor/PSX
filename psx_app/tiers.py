"""Tiered Auto-buy: one budget split into a Low Risk, a Medium Risk and a High Risk pool, each with its own rules.

The default split is Cautious: 60% Low Risk / 30% Medium Risk / 10% High Risk of the robots' budget. A stock's tier is the rating the rest of
the app uses (classify.py: SAFE = Low, MEDIUM = Medium, HIGH = High; a stock with too little history to rate is never bought in this mode).

    Low Risk     Long-Term and Medium-Term set-ups; position sized so that a stop-out loses 1.0% of the profile's equity.
    Medium Risk  Medium-Term and Short-Term set-ups; Auto-buy score of at least 72 AND institutions net buyers of the sector (NCCPL, last 5 saved days);
                 1.0% equity risk.
    High Risk    Short-Term set-ups only; a fresh STRONG BUY (Auto-buy always needs that), not flagged Extended by the Score Lab, average daily turnover of
                 at least PKR 10M, a hard 2.5% stop-loss, and 0.5% equity risk.

Everything is a setting except the horizon lists (which horizon belongs to which tier is the design). Simulated money; not investment advice.
"""
from . import horizon
from .util import pkr

KEYS = ("low", "mid", "high")
STOCK_TIER = {"SAFE": "low", "MEDIUM": "mid", "HIGH": "high"}          # companies.tier -> tier key
DB_TIER = {v: k for k, v in STOCK_TIER.items()}
LABEL = {"low": "Low Risk", "mid": "Medium Risk", "high": "High Risk"}
HORIZONS = {"low": ("long", "medium"), "mid": ("medium", "short"), "high": ("short",)}     # in order of preference
PRESETS = {"cautious": (60.0, 30.0, 10.0), "balanced": (40.0, 40.0, 20.0), "growth": (25.0, 45.0, 30.0)}
PRESET_LABEL = {"cautious": "Cautious 60 / 30 / 10", "balanced": "Balanced 40 / 40 / 20", "growth": "Growth 25 / 45 / 30"}
DEFAULTS = {"tier_low_pct": 60.0, "tier_mid_pct": 30.0, "tier_high_pct": 10.0,
            "tier_risk_low": 1.0, "tier_risk_mid": 1.0, "tier_risk_high": 0.5,            # % of the profile's equity lost if the stop is hit
            "tier_mid_min_score": 72.0, "tier_high_min_turnover": 10_000_000, "tier_high_stop": 2.5}

AGGRESSIVENESS_ORDER = ("conservative", "balanced", "aggressive", "turbo")
AGGRESSIVENESS_MODES = {
    "conservative": {
        "id": "conservative",
        "label": "Conservative",
        "badge": "60 / 30 / 10",
        "tagline": "Capital preservation · 0.5% risk · Min 78",
        "tier_low_pct": 60.0, "tier_mid_pct": 30.0, "tier_high_pct": 10.0,
        "tier_risk_low": 0.5, "tier_risk_mid": 0.5, "tier_risk_high": 0.5,
        "risk_per_trade": 0.5,
        "min_score": 78.0, "tier_mid_min_score": 78.0,
        "max_per_sector": 1, "max_high_risk_pct": 10.0, "max_sector_pct": 25.0,
        "pyramiding": False, "pyramid_trigger_pct": 2.5, "relvol_priority": False,
    },
    "balanced": {
        "id": "balanced",
        "label": "Balanced",
        "badge": "45 / 35 / 20",
        "tagline": "Steady growth · 1.0% risk · Min 72",
        "tier_low_pct": 45.0, "tier_mid_pct": 35.0, "tier_high_pct": 20.0,
        "tier_risk_low": 1.0, "tier_risk_mid": 1.0, "tier_risk_high": 1.0,
        "risk_per_trade": 1.0,
        "min_score": 72.0, "tier_mid_min_score": 72.0,
        "max_per_sector": 1, "max_high_risk_pct": 20.0, "max_sector_pct": 25.0,
        "pyramiding": False, "pyramid_trigger_pct": 2.5, "relvol_priority": False,
    },
    "aggressive": {
        "id": "aggressive",
        "label": "Aggressive Growth",
        "badge": "25 / 40 / 35",
        "tagline": "Scale winners · 1.5% risk · Pyramiding ON",
        "tier_low_pct": 25.0, "tier_mid_pct": 40.0, "tier_high_pct": 35.0,
        "tier_risk_low": 1.5, "tier_risk_mid": 1.5, "tier_risk_high": 1.5,
        "risk_per_trade": 1.5,
        "min_score": 68.0, "tier_mid_min_score": 68.0,
        "max_per_sector": 2, "max_high_risk_pct": 35.0, "max_sector_pct": 35.0,
        "pyramiding": True, "pyramid_trigger_pct": 2.5, "relvol_priority": False,
    },
    "turbo": {
        "id": "turbo",
        "label": "Turbo Alpha",
        "badge": "15 / 35 / 50",
        "tagline": "RelVol >= 2x breakouts · 2.0% risk · Pyramiding ON",
        "tier_low_pct": 15.0, "tier_mid_pct": 35.0, "tier_high_pct": 50.0,
        "tier_risk_low": 2.0, "tier_risk_mid": 2.0, "tier_risk_high": 2.0,
        "risk_per_trade": 2.0,
        "min_score": 65.0, "tier_mid_min_score": 65.0,
        "max_per_sector": 2, "max_high_risk_pct": 50.0, "max_sector_pct": 40.0,
        "pyramiding": True, "pyramid_trigger_pct": 2.5, "relvol_priority": True,
    },
}

_MODE_KEYS = ("tier_low_pct", "tier_mid_pct", "tier_high_pct", "tier_risk_low", "tier_risk_mid", "tier_risk_high",
              "min_score", "tier_mid_min_score", "max_per_sector", "max_high_risk_pct", "max_sector_pct",
              "pyramiding", "pyramid_trigger_pct", "relvol_priority")


def mode_patch(mode):
    """Scanner config values for one of the 4 aggressiveness modes."""
    if mode not in AGGRESSIVENESS_MODES:
        raise ValueError("Aggressiveness mode must be conservative, balanced, aggressive or turbo")
    m = AGGRESSIVENESS_MODES[mode]
    out = {k: m[k] for k in _MODE_KEYS}
    out["risk"] = "tiered"
    out["aggressiveness_mode"] = mode
    return out


def aggressiveness_of(cfg):
    """'conservative' | 'balanced' | 'aggressive' | 'turbo' | 'custom' for the saved config."""
    if not cfg or cfg.get("risk") != "tiered":
        return "custom"
    for name in AGGRESSIVENESS_ORDER:
        m = AGGRESSIVENESS_MODES[name]
        ok = True
        for k in ("tier_low_pct", "tier_mid_pct", "tier_high_pct", "tier_risk_low", "tier_risk_mid", "tier_risk_high", "min_score"):
            if abs(float(cfg.get(k, -1)) - float(m[k])) > 0.01:
                ok = False
                break
        if ok and int(cfg.get("max_per_sector", -1)) == int(m["max_per_sector"]) and bool(cfg.get("pyramiding", False)) == bool(m["pyramiding"]) and bool(cfg.get("relvol_priority", False)) == bool(m["relvol_priority"]):
            return name
    return "custom"


def split(cfg):
    """{'low': 60.0, 'mid': 30.0, 'high': 10.0}: each tier's share of the budget (%)."""
    return {k: float(cfg.get(f"tier_{k}_pct", DEFAULTS[f"tier_{k}_pct"])) for k in KEYS}


def check_split(low, mid, high):
    """The three shares as floats; raises ValueError unless each is 0-100 and together they make 100."""
    vals = [float(low), float(mid), float(high)]
    if any(v < 0 or v > 100 for v in vals) or abs(sum(vals) - 100.0) > 0.01:
        raise ValueError(f"The three shares must be between 0 and 100 and add up to 100 (they add up to {sum(vals):g})")
    return vals


def preset_of(cfg):
    """'cautious' | 'balanced' | 'growth' | 'custom' for the saved split."""
    s = split(cfg)
    for name, (a, b, c) in PRESETS.items():
        if abs(s["low"] - a) < 0.01 and abs(s["mid"] - b) < 0.01 and abs(s["high"] - c) < 0.01:
            return name
    return "custom"


def is_on(cfg):
    return cfg.get("risk") == "tiered"


def tier_of(comp):
    """'low' | 'mid' | 'high' for a companies row, or None when the stock is not rated yet."""
    return STOCK_TIER.get((comp or {}).get("tier"))


def pool_room(cfg, base, tier, exp):
    """PKR still free in a tier's pool: its share of `base` (the robots' budget) minus what the robots already hold in that tier."""
    used = (exp.get("tiers") or {}).get(DB_TIER[tier], 0.0)
    return max(base * split(cfg)[tier] / 100.0 - used, 0.0)


def plan_cfg(cfg, tier):
    """The config the exit plan is made with: High Risk buys get a hard stop-loss (2.5% unless changed) instead of the range-based one."""
    if tier == "high":
        return {**cfg, "hz_short_stop": cfg.get("tier_high_stop") or DEFAULTS["tier_high_stop"]}
    return cfg


def lab_cfg(cfg, tier):
    """The config the Score Lab guard is run with: a High Risk stock flagged Extended is always skipped, whatever the Extended switch says."""
    return {**cfg, "skip_extended": True} if tier == "high" else cfg


def min_score(cfg, tier):
    """The lowest Auto-buy score for a tier: the profile's minimum, or 72 for Medium Risk when that is higher."""
    base = float(cfg.get("min_score") or 0)
    return max(base, float(cfg.get("tier_mid_min_score") or 0)) if tier == "mid" else base


def min_turnover(cfg, tier):
    """The liquidity floor (PKR, 20-day average turnover) for a tier: the profile's floor, or at least PKR 10M for High Risk."""
    base = float(cfg.get("min_turnover") or 0)
    return max(base, float(cfg.get("tier_high_min_turnover") or 0)) if tier == "high" else base


def gate(cfg, comp, score, hz, allowed):
    """Apply the tier's rules to one stock that has a fresh STRONG BUY. `allowed` = the horizons switched on for Auto-buy.
    Returns (reason, hz): reason is the sentence for the scan table when the stock is not bought (hz unchanged), else None and `hz` is the
    stock's classification with the horizon this tier buys it for (a stock that fits several horizons is bought for the tier's preferred one)."""
    tier = tier_of(comp)
    if tier is None:
        return "Skipped: it has no risk rating yet (too little price history), so no tier pool applies", hz
    if tier == "mid":
        need = min_score(cfg, "mid")
        if score < need:
            return f"Medium Risk stocks need a score of {need:g} or more (this one has {score:g})", hz
        fl = hz.get("flow") or {}
        if not fl.get("known"):
            return "Medium Risk stocks need institutions buying the sector, and there is no saved NCCPL data for its sector", hz
        if (fl.get("inflow_5d") or 0) <= 0:
            return f"Medium Risk stocks need institutions to be net buyers of {fl.get('sector') or 'the sector'}; over the last 5 saved days they were not", hz
    cards = hz.get("cards") or {}
    for h in HORIZONS[tier]:
        if h in allowed and (cards.get(h) or {}).get("ok"):
            card = cards[h]
            return None, {**hz, "horizon": h, "fit": "full", "label": horizon.HORIZONS[h]["label"], "plan": card, "reasons": card.get("why") or hz.get("reasons")}
    names = " or ".join(horizon.HORIZONS[h]["label"] for h in HORIZONS[tier] if h in allowed) or "none of the horizons switched on"
    return f"{LABEL[tier]} stocks are bought for {names} set-ups only, and this one has none right now", hz


def risk_spend(cfg, tier, equity, price, stop):
    """PKR to put in a position so that being stopped out at `stop` loses the tier's % of the profile's equity (the ticket's rule, per tier)."""
    pct = float(cfg.get(f"tier_risk_{tier}", DEFAULTS[f"tier_risk_{tier}"]))
    dist = (price - stop) / price if price and stop and stop < price else 0.0
    if dist <= 0 or equity <= 0 or pct <= 0:
        return 0.0
    return equity * pct / 100.0 / dist


def summary(cfg, base, exp):
    """For the settings page: per tier the share, the pool in PKR, what is invested, what is free, and the rules in words."""
    s = split(cfg)
    rules = {"low": "Long-Term and Medium-Term set-ups; %g%% equity risk per position" % cfg.get("tier_risk_low", 1.0),
             "mid": "Medium-Term and Short-Term set-ups; score %g or more and institutions buying the sector; %g%% equity risk"
                    % (cfg.get("tier_mid_min_score", 72.0), cfg.get("tier_risk_mid", 1.0)),
             "high": "Short-Term set-ups only; STRONG BUY, not Extended, turnover PKR %s or more, %g%% stop, %g%% equity risk"
                     % (f"{(cfg.get('tier_high_min_turnover') or 0) / 1e6:g}M", cfg.get("tier_high_stop", 2.5), cfg.get("tier_risk_high", 0.5))}
    out = []
    for k in KEYS:
        used = (exp.get("tiers") or {}).get(DB_TIER[k], 0.0)
        pool = base * s[k] / 100.0
        out.append({"tier": k, "label": LABEL[k], "pct": s[k], "pool": round(pool, 2), "used": round(used, 2), "free": round(max(pool - used, 0.0), 2), "rules": rules[k]})
    return out
