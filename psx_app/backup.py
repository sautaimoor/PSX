"""Settings backup: every Auto-Trading, Horizon, Asad, agent-watch and Risk & Costs parameter of one profile in one portable JSON file.

Export  - `export_settings(pid)` returns a plain dict (the web layer sends it as a download). It holds the numbers and choices only: no WhatsApp keys,
          no phone tokens, no passwords, no trades or holdings.
Import  - `import_settings(pid, data)` checks the file and applies it section by section through the same validators the settings pages use, so a
          bad value is refused with a reason instead of being saved. The on/off switches (Auto-buy on, Auto-sell, Asad on, Autopilot on, paused, agent
          watch mode) are written to the file for review but are never changed by an import: restoring numbers must not start or stop any trading.
Simulated money only; nothing here is investment advice.
"""
from . import asad, db, scanner, signals, trading
from .agents import watch
from .config import DEFAULT_SETTINGS
from .util import iso

FORMAT = "psx-smart-advisor-settings"
VERSION = 1
# Risk & Costs page (plus the signal source and a few data limits the Auto-Trading page depends on)
GLOBAL_KEYS = ("low_vol", "high_vol", "vol_window", "fee_bps", "broker_min_per_share", "sales_tax_pct", "other_charges_bps", "cooldown_days", "loss_cooldown_days",
               "universe", "signal_source", "signal_ttl_min", "buy_signal_max_age_min", "show_investing_warnings", "review_days", "backfill_bars", "backfill_auto")
RANGES = {"low_vol": (0.1, 20), "high_vol": (0.1, 30), "vol_window": (20, 250), "fee_bps": (0, 500), "broker_min_per_share": (0, 10), "sales_tax_pct": (0, 100),
          "other_charges_bps": (0, 500), "cooldown_days": (0, 60), "loss_cooldown_days": (0, 60), "signal_ttl_min": (1, 1440), "buy_signal_max_age_min": (1, 10080),
          "review_days": (7, 3650), "backfill_bars": (250, 780)}
PROFILE_KEYS = ("interval_min", "max_profit_pct", "max_loss_pct", "max_alloc_pct", "market_hours_only", "whatsapp_on", "manage_manual", "keep_if_strong", "trail_pct", "shariah_only")
SWITCHES = ("on", "auto_sell")                  # Auto-buy's own switches; Asad's is "on" as well


def export_settings(pid):
    """The backup of one profile as a dict ready for json.dumps."""
    p = trading.get_profile(pid)
    buy, ad, aw = scanner.get_cfg(pid), asad.get_cfg(pid), watch.get_config(pid)
    return {"format": FORMAT, "version": VERSION, "exported_at": iso(),
            "note": "Simulated money only; not investment advice. Numbers and choices only: no keys, passwords, trades or holdings. "
                    "The on/off switches are listed under 'switches' for review and are not changed by an import.",
            "profile": {"id": p["id"], "name": p["name"]},
            "risk_and_costs": {k: db.get_setting(k) for k in GLOBAL_KEYS},
            "autopilot": {k: p[k] for k in PROFILE_KEYS},
            "auto_buy": {k: v for k, v in buy.items() if k not in SWITCHES},
            "asad": {k: v for k, v in ad.items() if k != "on"},
            "agent_watch": {k: v for k, v in aw.items() if k != "mode"},
            "switches": {"autopilot_on": bool(p["autopilot_on"]), "paused": bool(p["paused"]), "auto_buy_on": bool(buy["on"]), "auto_sell": bool(buy["auto_sell"]),
                         "asad_on": bool(ad["on"]), "agent_watch_mode": aw["mode"]}}


def _check_global(key, v):
    """The value coerced to the type of the setting's default, or ValueError."""
    d = DEFAULT_SETTINGS[key]
    if isinstance(d, bool):
        if not isinstance(v, bool):
            raise ValueError("must be true or false")
        return v
    if isinstance(d, (int, float)):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("must be a number")
        lo, hi = RANGES.get(key, (0, 1e9))
        if not lo <= v <= hi:
            raise ValueError(f"must be between {lo:g} and {hi:g}")
        return type(d)(v) if isinstance(d, int) and float(v) == int(v) else float(v) if isinstance(d, float) else int(v)
    if key == "signal_source" and v not in signals.VALID_MODES:
        raise ValueError("must be auto, psx or investing")
    if key == "universe" and v not in ("indices", "all"):
        raise ValueError("must be indices or all")
    return v


def import_settings(pid, data):
    """Apply a backup to profile `pid`. Returns {applied: {section: [keys]}, errors: {section: text}, skipped: [text]}; raises ValueError for a file that
    is not a backup of this app at all."""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("That is not a settings backup made by this app (the file should have been made with 'Export All Settings')")
    if not isinstance(data.get("version"), int) or data["version"] > VERSION:
        raise ValueError("That backup was made by a newer version of the app and cannot be read here")
    trading.get_profile(pid)
    out = {"applied": {}, "errors": {}, "skipped": []}

    def section(name, fn):
        body = data.get(name)
        if body is None:
            return
        if not isinstance(body, dict):
            out["errors"][name] = "this part of the file is not a list of settings"
            return
        try:
            keys = fn(body)
            if keys:
                out["applied"][name] = keys
        except (ValueError, KeyError, TypeError, trading.OrderError) as e:
            out["errors"][name] = str(e.args[0] if isinstance(e, KeyError) and e.args else e)[:300]

    def risk_costs(body):
        got, bad = {}, []
        for k, v in body.items():
            if k not in GLOBAL_KEYS:
                out["skipped"].append(f"risk_and_costs.{k}: not a setting this backup restores")
                continue
            try:
                got[k] = _check_global(k, v)
            except ValueError as e:
                bad.append(f"{k} {e}")
        lo, hi = got.get("low_vol", db.get_setting("low_vol")), got.get("high_vol", db.get_setting("high_vol"))
        if lo >= hi:
            bad.append("low_vol must be below high_vol")
        if bad:
            raise ValueError("; ".join(bad))                                  # nothing from this section is saved unless every value is good
        for k, v in got.items():
            db.set_setting(k, v)
        return sorted(got)

    def autopilot(body):
        fields = {k: v for k, v in body.items() if k in PROFILE_KEYS}
        out["skipped"] += [f"autopilot.{k}: not a setting this backup restores" for k in body if k not in PROFILE_KEYS]
        trading.update_profile(pid, fields)
        return sorted(fields)

    def auto_buy(body):
        cur = scanner.get_cfg(pid)
        raw = {k: v for k, v in body.items() if k not in SWITCHES and k != "shortlist" and (k in scanner.DEFAULT_CFG or k.startswith("hz_"))}
        out["skipped"] += [f"auto_buy.{k}: not a setting this backup restores" for k in body if k not in raw and k not in SWITCHES and k != "shortlist"]
        scanner.set_cfg(pid, {**raw, "on": cur["on"], "auto_sell": cur["auto_sell"]})
        return sorted(raw)

    def asad_cfg(body):
        raw = {k: v for k, v in body.items() if k in ("budget", "max_positions")}
        out["skipped"] += [f"asad.{k}: not a setting this backup restores" for k in body if k not in raw and k not in asad.DEFAULT_CFG]
        asad.set_cfg(pid, {**raw, "on": asad.get_cfg(pid)["on"]})
        return sorted(raw)

    def agent_watch(body):
        raw = {k: v for k, v in body.items() if k in ("agent", "symbols", "strategy", "stop_loss_pct")}
        out["skipped"] += [f"agent_watch.{k}: not a setting this backup restores" for k in body if k not in raw and k not in watch.DEFAULT_CFG]
        watch.set_config(pid, raw)
        return sorted(raw)

    section("risk_and_costs", risk_costs)
    section("autopilot", autopilot)
    section("auto_buy", auto_buy)
    section("asad", asad_cfg)
    section("agent_watch", agent_watch)
    n = sum(len(v) for v in out["applied"].values())
    db.log_event(pid, "user", f"Imported a settings backup ({n} settings restored" + (f", {len(out['errors'])} part(s) refused" if out["errors"] else "") + ")",
                 {"children": [{"t": f"{k}: {', '.join(v)}", "k": "info"} for k, v in out["applied"].items()]
                              + [{"t": f"{k} refused: {v}", "k": "warn"} for k, v in out["errors"].items()]})
    return out
