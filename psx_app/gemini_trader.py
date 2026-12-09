"""Gemini AI Portfolio Manager & External AI Decision Engine.

Runs alongside Auto-Buy and Asad (PyBroker) with its own dedicated budget, holdings ownership ('gemini'),
and a configurable 6x/day trading-day schedule (default: 09:30, 10:30, 11:30, 12:30, 14:00, 15:15 PKT).

Architecture
1. build_snapshot(pid)
   Collects a compact, high-signal JSON snapshot of:
   - Profile cash, equity, Gemini budget usage, and open positions (with live P&L, horizon levels, verdicts, hold days)
   - KSE-100 market regime (Bull > 20-DMA vs Bear < 20-DMA) and macro index strip
   - NCCPL 5-day 4-group smart-money sector flows (REG + FUT alignment/crowding + NDM; BNB isolated)
   - Self-learning strategy archetype performance & multipliers
   - Top liquid PSX candidates ranked by Composite Alpha with exact Fee-Edge net upside %
2. call_gemini(snapshot, cfg, api_key=None, model=None)
   Calls the Google Gemini REST API (`generateContent` with strict JSON `responseSchema`) so Gemini
   acts as an autonomous Chief Investment Officer returning structured BUY / SELL / HOLD decisions.
3. apply_decisions(pid, payload, actor="GEMINI", allow_manual_scope=False)
   Shared deterministic execution engine used by BOTH the built-in Gemini AI scheduler AND the external
   AI Decision API (`POST /api/m/v1/profiles/<pid>/ai/decisions`). Enforces hard Python guardrails:
   budget cap, max positions, max allocation %, Shariah-only, min turnover, sector cap, circuit limits,
   cooldown, Fee-Edge Gate (>= 2.0% net after PSX charges), KSE-100 Bear 0.5x scaling, and automatic
   Horizon Plan + Two-Stage Exit + Breakeven + ATR(14) Trail attachment on every BUY.

Simulated money only. Not investment advice.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import timedelta

import requests

from . import auto_learner, charges, db, dayscore, digest, health, horizon, market, nccpl, pipeline, scanner, signals, tiers, trading
from .util import iso, now_pkt, pkr, safe_symbol, to_p

log = logging.getLogger("psx.gemini")

VALID_MODELS = ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.5-pro", "gemini-2.5-pro", "gemini-2.5-flash")
MODEL_RE = re.compile(r"^gemini-[A-Za-z0-9._-]{2,70}$")
DEFAULT_SCHEDULE = "09:30,10:30,11:30,12:30,14:00,15:15"
SLOT_GRACE_MIN = 25
GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
HISTORY_LIMIT = 20

DEFAULT_CFG = {
    "on": False,
    "budget": 0.0,
    "max_positions": 5,
    "max_alloc_pct": 25.0,
    "min_turnover": 15_000_000.0,
    "max_per_sector": 1,
    "min_confidence": 65,
    "min_position": 40_000.0,
}

_locks, _guard = {}, threading.Lock()
_running = set()


# ---------------------------------------------------------------- config & schedule
def parse_schedule(raw):
    """Parse comma-separated HH:MM PKT slots -> sorted unique list of 'HH:MM' strings."""
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = [x.strip() for x in str(raw or "").replace(";", ",").split(",")]
    out = []
    for tok in parts:
        if not tok:
            continue
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", tok):
            raise ValueError(f"Schedule time '{tok}' must be 24-hour HH:MM (e.g. 09:30,10:30,11:30,12:30,14:00,15:15)")
        if tok not in out:
            out.append(tok)
    if not out:
        raise ValueError("Provide at least one schedule time (e.g. 09:30,12:30,15:15)")
    if len(out) > 12:
        raise ValueError("At most 12 scheduled runs per day")
    return sorted(out)


def scheduled_slots():
    raw = db.get_setting("gemini_schedule") or DEFAULT_SCHEDULE
    try:
        return parse_schedule(raw)
    except ValueError:
        return parse_schedule(DEFAULT_SCHEDULE)


def api_key():
    return (db.get_setting("gemini_api_key") or "").strip()


def validate_model(raw):
    m = str(raw or "").strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    if not MODEL_RE.match(m):
        raise ValueError("Gemini model must look like gemini-3.5-flash-lite")
    return m


def model_name():
    m = (db.get_setting("gemini_model") or VALID_MODELS[0]).strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    return m if MODEL_RE.match(m) else VALID_MODELS[0]


def list_models(api_key_override=None):
    """Query Google AI Studio for live Gemini models available to this API key (supports generateContent)."""
    key = (api_key_override or api_key()).strip()
    if not key:
        return list(VALID_MODELS)
    try:
        r = requests.get(GEMINI_MODELS_URL, params={"key": key, "pageSize": 100}, timeout=20)
        if r.status_code >= 300:
            raise trading.OrderError(f"Gemini API HTTP {r.status_code}: {r.text[:160]}")
        items = r.json().get("models") or []
    except requests.RequestException as e:
        raise trading.OrderError(f"Could not fetch Gemini models: {e}")
    found = []
    for it in items:
        nm = str(it.get("name") or "")
        if nm.startswith("models/"):
            nm = nm[len("models/"):]
        methods = it.get("supportedGenerationMethods") or []
        if nm.startswith("gemini-") and "generateContent" in methods and "embedding" not in nm and "tts" not in nm and "image" not in nm:
            if nm not in found:
                found.append(nm)
    # Sort newest/recommended Flash & Pro models first
    def _rank(name):
        score = 0
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
        ver = float(m.group(1)) if m else 0.0
        if "flash-lite" in name:
            score = 3
        elif "flash" in name:
            score = 2
        elif "pro" in name:
            score = 1
        return (-ver, -score, name)
    found.sort(key=_rank)
    return found or list(VALID_MODELS)


def configured():
    return bool(api_key())


def get_cfg(pid):
    cfg = dict(DEFAULT_CFG)
    cfg.update(db.get_kv(f"gemini:{pid}", {}) or {})
    return cfg


def invested(pid):
    """(cost in PKR, number of positions) of open positions owned by Gemini AI."""
    own = trading.owners(pid)
    mine = [s for s, o in own.items() if o == "gemini"]
    if not mine:
        return 0.0, 0
    rows = db.rows("SELECT symbol, cost_p FROM holdings WHERE profile_id=?", (pid,))
    return sum(x["cost_p"] for x in rows if x["symbol"] in mine) / 100.0, len(mine)


def check_split(pid, gemini_budget=None):
    """Ensure Auto-buy + Asad + Gemini budgets together fit inside the profile's equity."""
    from . import asad
    a_cfg, s_cfg, g_cfg = scanner.get_cfg(pid), asad.get_cfg(pid), get_cfg(pid)
    g_on = g_cfg["on"] or gemini_budget is not None
    if not g_on:
        return
    auto_b = a_cfg["budget"] if a_cfg["on"] else 0.0
    asad_b = s_cfg["budget"] if s_cfg["on"] else 0.0
    gem_b = g_cfg["budget"] if gemini_budget is None else gemini_budget
    equity = trading.portfolio(pid)["scorecard"]["equity"]
    if auto_b + asad_b + gem_b > equity + 0.5:
        raise trading.OrderError(
            f"Auto-buy (PKR {auto_b:,.0f}) + Asad (PKR {asad_b:,.0f}) + Gemini AI (PKR {gem_b:,.0f}) "
            f"exceeds this profile's equity (PKR {equity:,.0f}). Lower one of the budgets so they fit."
        )


def set_cfg(pid, raw):
    trading.get_profile(pid)
    cfg = get_cfg(pid)
    # Optional global settings bundled in the same Save button
    if "api_key" in raw and raw["api_key"] != "********":
        db.set_setting("gemini_api_key", str(raw["api_key"] or "").strip())
    if "model" in raw and raw["model"]:
        try:
            m = validate_model(raw["model"])
        except ValueError as e:
            raise trading.OrderError(str(e))
        db.set_setting("gemini_model", m)
    if "schedule" in raw and raw["schedule"] is not None:
        slots = parse_schedule(raw["schedule"])
        db.set_setting("gemini_schedule", ",".join(slots))

    try:
        if "budget" in raw:
            cfg["budget"] = float(raw["budget"])
            if cfg["budget"] < 0:
                raise ValueError
        if "max_positions" in raw:
            cfg["max_positions"] = int(raw["max_positions"])
            if not 1 <= cfg["max_positions"] <= 20:
                raise ValueError
        if "max_alloc_pct" in raw:
            cfg["max_alloc_pct"] = float(raw["max_alloc_pct"])
            if not 5 <= cfg["max_alloc_pct"] <= 100:
                raise ValueError
        if "min_turnover" in raw:
            cfg["min_turnover"] = float(raw["min_turnover"])
            if cfg["min_turnover"] < 0:
                raise ValueError
        if "max_per_sector" in raw:
            cfg["max_per_sector"] = int(raw["max_per_sector"])
            if not 0 <= cfg["max_per_sector"] <= 10:
                raise ValueError
        if "min_confidence" in raw:
            cfg["min_confidence"] = int(raw["min_confidence"])
            if not 1 <= cfg["min_confidence"] <= 100:
                raise ValueError
        if "min_position" in raw:
            cfg["min_position"] = float(raw["min_position"])
            if cfg["min_position"] < 0:
                raise ValueError
    except (TypeError, ValueError):
        raise trading.OrderError("Invalid Gemini AI parameter: check budget, max positions (1-20), allocation (5-100%), confidence (1-100), and turnover")

    if "on" in raw:
        cfg["on"] = bool(raw["on"])
    if cfg["on"]:
        if cfg["budget"] <= 0:
            raise trading.OrderError("Enter a budget (PKR) for Gemini AI before switching it on")
        if "on" in raw or "budget" in raw:
            check_split(pid, gemini_budget=cfg["budget"])
    before = db.get_kv(f"gemini:{pid}", None)
    db.set_kv(f"gemini:{pid}", cfg)
    if before != cfg:
        db.log_event(
            pid,
            "user",
            (f"Gemini AI is on: up to PKR {cfg['budget']:,.0f} in at most {cfg['max_positions']} stocks ({model_name()})"
             if cfg["on"] else "Gemini AI is off"),
        )
    return cfg


# ---------------------------------------------------------------- rich context snapshot
def build_snapshot(pid, max_candidates=18):
    """Build a compact, comprehensive JSON snapshot for Gemini AI or an external AI agent."""
    p = trading.get_profile(pid)
    cfg = get_cfg(pid)
    sc_cfg = scanner.get_cfg(pid)
    pf = trading.portfolio(pid)
    sc = pf["scorecard"]
    used, n_pos = invested(pid)
    remaining = max(0.0, cfg["budget"] - used) if cfg["budget"] > 0 else sc["available_cash"]

    regime = scanner.market_regime()
    reg_tag = auto_learner.regime_tag(regime)
    sec_ranks, sec_flow_pts, flows5 = scanner.sector_inflow_ranks()
    learner = auto_learner.dashboard(pid)

    # Holdings split: Gemini's own holdings in full detail + other holdings summary (so Gemini avoids sector duplication)
    own_map = trading.owners(pid)
    h_rows = {r["symbol"]: r for r in db.rows("SELECT * FROM holdings WHERE profile_id=?", (pid,))}
    c_rows = {r["symbol"]: r for r in db.rows("SELECT symbol, sector, tier, price_p, volume, change_pct, volatility FROM companies")}
    gemini_holdings, other_holdings, held_sectors = [], [], {}
    for h in pf["holdings"]:
        sym = h["symbol"]
        comp = c_rows.get(sym) or {}
        sec_code, sec_name = nccpl.sector_for(comp.get("sector"))
        held_sectors[sec_code] = held_sectors.get(sec_code, 0) + 1
        hr = h_rows.get(sym) or {}
        item = {
            "symbol": sym,
            "owner": h.get("owner") or own_map.get(sym, "auto"),
            "sector": sec_name,
            "sector_code": sec_code,
            "tier": comp.get("tier") or "UNRATED",
            "shares": h["shares"],
            "avg_cost": h["avg_cost"],
            "price": h["price"],
            "value": h["value"],
            "pl_pkr": h["pl"],
            "pl_pct": h["pl_pct"],
            "hold_days": auto_learner.trading_days_held(hr.get("opened")),
            "horizon": h.get("horizon"),
            "stop": h.get("stop"),
            "target": h.get("target"),
            "verdict": h.get("verdict"),
            "rsi": h.get("rsi"),
            "exit_status": h.get("exit_status"),
            "archetype": hr.get("archetype") or "",
        }
        if item["owner"] == "gemini":
            gemini_holdings.append(item)
        else:
            other_holdings.append({k: item[k] for k in ("symbol", "owner", "sector", "value", "pl_pct", "verdict", "horizon")})

    # Top liquid PSX candidates ranked by Composite Alpha
    cand_cfg = {
        **sc_cfg,
        "risk": "all",
        "min_turnover": max(float(cfg.get("min_turnover") or 0), 10_000_000.0),
        "max_per_sector": 0,   # let snapshot show top candidates across all sectors; guardrails enforce cap at execution
    }
    hist_cache = {}
    raw_cands = scanner._candidates(pid, cand_cfg, p, hist_cache=hist_cache, need_investing=False)
    zones = dayscore.zones()
    candidates = []
    for pre, sym, comp, mom in raw_cands[: max(max_candidates * 2, 30)]:
        sig = signals.best(sym) or {}
        _, avg_vol, avg_turn = hist_cache.get(sym) or scanner._hist_stats(sym)
        rvol = round((comp["volume"] or 0) / avg_vol, 2) if avg_vol and comp.get("volume") else None
        sec_code, sec_name = nccpl.sector_for(comp.get("sector"))
        inflow_rank = sec_ranks.get(sec_code, 50.0)
        flow_pts = sec_flow_pts.get(sec_code, 50.0)
        fsec = ((flows5 or {}).get("sectors") or {}).get(sec_code) or {}
        sc_val = scanner.score(sig.get("ma_buy"), sig.get("ma_sell"), sig.get("rsi"), sig.get("macd"), mom, comp["volatility"], comp["change_pct"])
        blended = scanner._blended_score(sc_val, comp, avg_turn, rvol, flow_pts)
        alpha, _ = scanner.composite_alpha_score(blended, inflow_rank, rvol)
        if fsec.get("fut_aligned"):
            alpha = round(min(100.0, alpha + 5.0), 1)
        elif fsec.get("fut_crowding"):
            alpha = round(max(0.0, alpha - 5.0), 1)
        hz = horizon.classify(sym, comp=comp, cfg=sc_cfg)
        pl = horizon.plan(hz["horizon"], comp["price_p"] / 100.0, (hz.get("tech") or {}).get("atr"), sc_cfg)
        edge_ok, edge_info = auto_learner.expected_edge_check(comp["price_p"], to_p(pl["target"]))
        arch = auto_learner.classify_archetype(sym, comp=comp, hz=hz, sig=sig, rvol=rvol, flow=fsec or hz.get("flow"))
        z = zones.get(sym) or {}
        candidates.append({
            "symbol": sym,
            "name": comp["name"],
            "sector": sec_name,
            "sector_code": sec_code,
            "tier": comp["tier"] or "UNRATED",
            "shariah": comp["shariah"],
            "price": pkr(comp["price_p"]),
            "change_pct": comp["change_pct"],
            "turnover_m": round((avg_turn or 0) / 1e6, 1),
            "rvol": rvol,
            "score": sc_val,
            "alpha": alpha,
            "verdict": sig.get("verdict"),
            "rsi": sig.get("rsi"),
            "mom_20d": None if mom is None else round(mom, 1),
            "volatility": None if comp["volatility"] is None else round(comp["volatility"], 2),
            "horizon": hz["horizon"],
            "horizon_fit": hz.get("fit"),
            "target_pct": pl["target_pct"],
            "stop_pct": pl["stop_pct"],
            "net_edge_pct": edge_info["net_edge_pct"],
            "fee_edge_ok": edge_ok,
            "nccpl_5d_inst_m": round(float(fsec.get("inst") or 0) / 1e6, 1) if fsec else None,
            "fut_signal": fsec.get("fut_signal") or "neutral",
            "archetype": arch,
            "learned_mult": auto_learner.size_multiplier(pid, arch),
            "extended": bool(z.get("extended")),
            "best_zone": (z.get("best") or {}).get("label"),
        })
    candidates.sort(key=lambda x: (x["alpha"], x["score"]), reverse=True)

    # Compact NCCPL smart-money top inflow/outflow sectors
    nccpl_top = []
    if flows5 and flows5.get("available"):
        secs = sorted((flows5.get("sectors") or {}).values(), key=lambda s: float(s.get("inst") or 0), reverse=True)
        for s in secs[:5] + (secs[-3:] if len(secs) > 5 else []):
            nccpl_top.append({
                "sector": s.get("sector"),
                "inst_5d_m": round(float(s.get("inst") or 0) / 1e6, 1),
                "foreign_m": round(float(s.get("foreign") or 0) / 1e6, 1),
                "local_inst_m": round(float(s.get("local_inst") or 0) / 1e6, 1),
                "retail_m": round(float(s.get("retail") or 0) / 1e6, 1),
                "fut_signal": s.get("fut_signal") or "neutral",
            })

    return {
        "generated_at": iso(),
        "profile": {
            "id": pid,
            "name": p["name"],
            "equity": sc["equity"],
            "cash": sc["available_cash"],
            "overall_pl": sc["overall_pl"],
            "overall_pl_pct": sc["overall_pl_pct"],
            "shariah_only": bool(p["shariah_only"]),
            "gemini_on": bool(cfg["on"]),
            "gemini_budget": cfg["budget"],
            "gemini_used": round(used, 2),
            "gemini_remaining": round(remaining, 2),
            "gemini_positions": n_pos,
            "max_positions": cfg["max_positions"],
            "max_alloc_pct": cfg["max_alloc_pct"],
            "max_per_sector": cfg["max_per_sector"],
            "min_turnover": cfg["min_turnover"],
            "min_confidence": cfg["min_confidence"],
        },
        "market_regime": {
            "tag": reg_tag,
            "regime": regime.get("regime"),
            "label": regime.get("label"),
            "scale": regime.get("scale", 1.0),
            "require_positive_flow": bool(regime.get("require_positive_flow")),
        },
        "nccpl_5d_sectors": nccpl_top,
        "self_learning": {
            "kpis": learner["kpis"],
            "archetypes": [
                {"id": a["id"], "trades": a["trades"], "win_rate": a["win_rate"], "profit_factor": a["profit_factor_label"],
                 "multiplier": a["multiplier"], "status": a["status"]}
                for a in learner["archetypes"]
            ],
        },
        "gemini_holdings": gemini_holdings,
        "other_holdings": other_holdings,
        "candidates": candidates[:max_candidates],
        "rules": {
            "round_trip_fee_pct": round(2.0 * charges.all_in_rate() * 100.0, 2),
            "min_expected_edge_pct": auto_learner.MIN_EXPECTED_EDGE_PCT,
            "note": "Simulated mock trading only. Return strict JSON decisions.",
        },
    }


# ---------------------------------------------------------------- Gemini REST caller
RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "market_stance": {"type": "STRING", "enum": ["bullish", "neutral", "defensive"]},
        "summary": {"type": "STRING"},
        "decisions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "enum": ["BUY", "SELL", "HOLD"]},
                    "symbol": {"type": "STRING"},
                    "allocation_pct": {"type": "NUMBER"},
                    "horizon": {"type": "STRING", "enum": ["short", "medium", "long"]},
                    "confidence": {"type": "INTEGER"},
                    "reason": {"type": "STRING"},
                },
                "required": ["action", "symbol", "confidence", "reason"],
            },
        },
    },
    "required": ["market_stance", "summary", "decisions"],
}

SYSTEM_PROMPT = (
    "You are Gemini AI, an autonomous, disciplined Pakistan Stock Exchange (PSX) portfolio manager "
    "operating a simulated paper portfolio. Your sole goal is steady, risk-adjusted net profit AFTER PSX fees (~0.43% round-trip).\n"
    "Rules:\n"
    "1. NEVER overtrade or churn. Only BUY when expected upside clearly exceeds PSX fees (net_edge_pct >= 2.0%), liquidity is strong, "
    "and momentum is NOT overextended (prefer score 70-85, RSI <= 66, extended == false, not fut_signal == 'crowding').\n"
    "2. Diversify across DISTINCT sectors. Avoid adding a second stock in a sector already held in gemini_holdings or other_holdings.\n"
    "3. Respect market_regime: in KSE100_BEAR (downtrend), be selective and favor positive nccpl_5d_inst_m sectors and SAFE/MEDIUM stocks.\n"
    "4. Respect self_learning: favor Boosted (1.5x) archetypes and avoid Throttled (0.25x) archetypes unless setup quality is exceptional.\n"
    "5. Manage open gemini_holdings: SELL losers with weakening verdict/trend or dead money held >= 4 trading days with flat P&L; "
    "HOLD strong winners and let Two-Stage Asymmetric Exits + ATR trailing stops lock profit.\n"
    "6. If no compelling setup exists right now, return an empty decisions list (or HOLD) and explain why in summary. Cash is a valid position.\n"
    "Return ONLY valid JSON matching the required schema. Keep reasons concise (<= 140 chars)."
)


def _extract_suggested_model(err_msg, tried_model):
    """Extract a recommended replacement model from a Google 404 deprecation message, else query live models."""
    for m in re.finditer(r"models/(gemini-[A-Za-z0-9._-]+)", err_msg or ""):
        cand = m.group(1).rstrip(".,;:")
        if cand != tried_model and MODEL_RE.match(cand):
            return cand
    return None


def call_gemini(snapshot, api_key_override=None, model_override=None):
    """Send snapshot to Google Gemini REST API and return parsed decision dict.
    Automatically falls back once on HTTP 404 model-deprecation errors to Google's recommended replacement model."""
    key = (api_key_override or api_key()).strip()
    if not key:
        raise trading.OrderError("Gemini API key is not configured. Add your free Google AI Studio key in Settings > Asad Agent > Gemini AI.")
    model = validate_model(model_override) if model_override else model_name()
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": "Analyze this live PSX portfolio & market snapshot and output your trading decisions:\n" + json.dumps(snapshot, separators=(",", ":"))}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        },
    }

    def _post(m_name):
        url = GEMINI_ENDPOINT.format(model=m_name)
        try:
            return requests.post(url, params={"key": key}, json=payload, timeout=45)
        except requests.RequestException as e:
            health.fail("gemini", f"Could not reach Gemini API: {e}")
            raise trading.OrderError(f"Could not reach Gemini API: {e}")

    r = _post(model)
    if r.status_code == 404:
        err_msg = r.text[:400]
        try:
            err_msg = (r.json().get("error") or {}).get("message") or err_msg
        except ValueError:
            pass
        fallback = _extract_suggested_model(err_msg, model)
        if not fallback:
            try:
                avail = [x for x in list_models(key) if x != model]
                fallback = avail[0] if avail else None
            except Exception:
                fallback = None
        if fallback:
            log.info("Gemini model %s returned 404; retrying automatically with %s", model, fallback)
            r2 = _post(fallback)
            if r2.status_code < 300:
                model = fallback
                r = r2
                if not model_override:
                    db.set_setting("gemini_model", fallback)
                    db.log_event(0, "system", f"Gemini AI switched model automatically to {fallback}")

    if r.status_code >= 300:
        msg = r.text[:220]
        try:
            err = r.json().get("error") or {}
            msg = err.get("message") or msg
        except ValueError:
            pass
        health.fail("gemini", f"Gemini API HTTP {r.status_code}: {msg[:140]}")
        raise trading.OrderError(f"Gemini API HTTP {r.status_code}: {msg[:200]}")
    health.ok("gemini")
    data = r.json()
    try:
        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(raw_text)
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise trading.OrderError(f"Gemini returned an unreadable decision response: {e}")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("decisions"), list):
        raise trading.OrderError("Gemini decision response missing 'decisions' list")
    parsed["_model"] = model
    return parsed


# ---------------------------------------------------------------- deterministic guardrail executor
def apply_decisions(pid, payload, actor="GEMINI", allow_manual_scope=False, enforce_budget=True):
    """Validate and execute structured AI decisions under hard Python risk guardrails.

    Used by BOTH the built-in Gemini AI runner (actor='GEMINI') AND the external Decision API
    (`POST /api/m/v1/profiles/<pid>/ai/decisions`).
    """
    p = trading.get_profile(pid)
    cfg = get_cfg(pid)
    sc_cfg = scanner.get_cfg(pid)
    res = {
        "ts": iso(),
        "actor": actor,
        "model": payload.get("_model") or payload.get("model") or actor,
        "market_stance": str(payload.get("market_stance") or "neutral").lower(),
        "summary": str(payload.get("summary") or "")[:400],
        "bought": [],
        "sold": [],
        "held": [],
        "skipped": [],
        "notes": [],
        "trade_ids": [],
    }
    if p["paused"]:
        res["notes"].append("Profile is paused — no decisions executed")
        return res

    raw_decs = payload.get("decisions") or []
    if not isinstance(raw_decs, list):
        raise trading.OrderError("'decisions' must be a list of action objects")

    regime = scanner.market_regime() if sc_cfg.get("regime_scaling", True) else {"regime": "neutral", "scale": 1.0, "require_positive_flow": False}
    reg_tag = auto_learner.regime_tag(regime)
    regime_scale = float(regime.get("scale", 1.0))

    # Normalize & partition: SELL first (frees cash & slots), then SET_PLAN / HOLD, then BUY
    sells, buys, others = [], [], []
    for item in raw_decs:
        if not isinstance(item, dict):
            continue
        act = str(item.get("action") or "").strip().upper()
        try:
            sym = safe_symbol(item.get("symbol"))
        except Exception:
            res["skipped"].append({"symbol": str(item.get("symbol") or "?"), "action": act, "reason": "invalid symbol"})
            continue
        conf = int(item.get("confidence") or 0)
        why = str(item.get("reason") or "")[:160]
        hz_req = str(item.get("horizon") or "").strip().lower()
        if hz_req not in horizon.HORIZONS:
            hz_req = None
        alloc = item.get("allocation_pct")
        try:
            alloc = float(alloc) if alloc is not None else None
        except (TypeError, ValueError):
            alloc = None
        rec = {"action": act, "symbol": sym, "confidence": conf, "reason": why, "horizon": hz_req, "allocation_pct": alloc}
        if act == "SELL":
            sells.append(rec)
        elif act == "BUY":
            buys.append(rec)
        else:
            others.append(rec)

    own = trading.owners(pid)
    allowed_owners = {"gemini", "manual"} if allow_manual_scope else {"gemini"}

    # 1) Execute approved SELLs
    for d in sells:
        sym = d["symbol"]
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol=?", (pid, sym))
        if not h:
            res["skipped"].append({**d, "reason": "not currently held"})
            continue
        owner = own.get(sym, "auto")
        if owner not in allowed_owners:
            res["skipped"].append({**d, "reason": f"owned by {owner}, not {actor}"})
            continue
        if d["confidence"] < cfg["min_confidence"]:
            res["skipped"].append({**d, "reason": f"confidence {d['confidence']} below minimum {cfg['min_confidence']}"})
            continue
        why_txt = f"{actor} sell (conf {d['confidence']}%): {d['reason'] or 'AI exit'}"
        try:
            t = trading.place_order(pid, sym, "SELL", h["shares"], actor, why_txt)
            res["trade_ids"].append(t["id"])
            res["sold"].append({"symbol": sym, "shares": t["shares"], "price": t["price"], "realized": t["realized"], "confidence": d["confidence"], "reason": d["reason"]})
        except trading.OrderError as e:
            res["skipped"].append({**d, "reason": str(e)})

    # 2) Handle HOLD / SET_PLAN
    for d in others:
        sym = d["symbol"]
        if d["action"] == "SET_PLAN":
            try:
                pl = trading.set_plan(pid, sym, d["horizon"], cfg=sc_cfg)
                res["held"].append({"symbol": sym, "action": "SET_PLAN", "horizon": pl["horizon"], "reason": d["reason"]})
            except trading.OrderError as e:
                res["skipped"].append({**d, "reason": str(e)})
        else:
            res["held"].append({"symbol": sym, "action": "HOLD", "confidence": d["confidence"], "reason": d["reason"]})

    # 3) Execute approved BUYs under strict Python guardrails
    buys.sort(key=lambda x: x["confidence"], reverse=True)
    used, n_open = invested(pid)
    budget = cfg["budget"] if (enforce_budget and cfg["budget"] > 0) else trading.portfolio(pid)["scorecard"]["equity"]
    remaining = max(0.0, budget - used)
    slots = max(0, cfg["max_positions"] - n_open)
    sec_counts = scanner.sector_counts(pid)
    cap_sector = int(cfg.get("max_per_sector") or 0)
    fee_mult = 1 + charges.all_in_rate()
    equity = trading.portfolio(pid)["scorecard"]["equity"]
    exp = pipeline.exposure(pid)
    min_turn = float(cfg.get("min_turnover") or 0)

    for d in buys:
        sym = d["symbol"]
        if slots <= 0:
            res["skipped"].append({**d, "reason": f"max positions ({cfg['max_positions']}) reached"})
            continue
        if d["confidence"] < cfg["min_confidence"]:
            res["skipped"].append({**d, "reason": f"confidence {d['confidence']} below minimum {cfg['min_confidence']}"})
            continue
        comp = db.row("SELECT * FROM companies WHERE symbol=?", (sym,))
        if not comp or not comp["price_p"]:
            res["skipped"].append({**d, "reason": "symbol not in discovered universe or no live price"})
            continue
        if db.row("SELECT 1 FROM holdings WHERE profile_id=? AND symbol=?", (pid, sym)):
            res["skipped"].append({**d, "reason": "already held in this profile"})
            continue
        if p["shariah_only"] and comp["shariah"] != "Islamic":
            res["skipped"].append({**d, "reason": "not Shariah-compliant (profile is Shariah-only)"})
            continue
        if trading.in_cooldown(pid, sym):
            res["skipped"].append({**d, "reason": "in re-buy cooldown"})
            continue
        if comp["change_pct"] is not None and comp["change_pct"] >= trading.CIRCUIT_PCT:
            res["skipped"].append({**d, "reason": "at upper circuit limit"})
            continue
        # Liquidity guardrail
        _, avg_vol, avg_turn = scanner._hist_stats(sym)
        live_turn = (comp["volume"] or 0) * (comp["price_p"] / 100.0)
        eff_turn = avg_turn if avg_turn is not None else live_turn
        if min_turn > 0 and eff_turn < min_turn:
            res["skipped"].append({**d, "reason": f"turnover PKR {eff_turn/1e6:.1f}M below minimum PKR {min_turn/1e6:.1f}M"})
            continue
        # Sector diversification guardrail
        sec_code, sec_name = nccpl.sector_for(comp.get("sector"))
        if cap_sector > 0 and sec_counts.get(sec_code, 0) >= cap_sector:
            res["skipped"].append({**d, "reason": f"sector {sec_name} already at limit ({cap_sector})"})
            continue
        # Horizon plan & Fee-Aware Expected Edge Gate (>= 2.0% net after PSX charges)
        hz = horizon.classify(sym, comp=comp, cfg=sc_cfg)
        if d["horizon"] and d["horizon"] in horizon.HORIZONS:
            hz = dict(hz, horizon=d["horizon"], plan=horizon.plan(d["horizon"], comp["price_p"] / 100.0, (hz.get("tech") or {}).get("atr"), sc_cfg))
        pl = hz.get("plan") or horizon.plan(hz["horizon"], comp["price_p"] / 100.0, (hz.get("tech") or {}).get("atr"), sc_cfg)
        edge_ok, edge_info = auto_learner.expected_edge_check(comp["price_p"], to_p(pl["target"]))
        if not edge_ok:
            res["skipped"].append({**d, "reason": edge_info["reason"]})
            continue
        # Position sizing (budget allocation * regime scale * self-learning weight, bounded by cash & caps)
        sig = signals.best(sym) or {}
        rvol = round((comp["volume"] or 0) / avg_vol, 2) if avg_vol and comp.get("volume") else None
        arch = auto_learner.classify_archetype(sym, comp=comp, hz=hz, sig=sig, rvol=rvol)
        learn_mult = auto_learner.size_multiplier(pid, arch) if sc_cfg.get("self_learning_weights", True) else 1.0
        alloc_pct = min(float(d["allocation_pct"] or cfg["max_alloc_pct"]), float(cfg["max_alloc_pct"]))
        alloc_pct = max(5.0, alloc_pct)
        cash = trading.get_profile(pid)["cash_p"] / 100.0
        target_spend = budget * (alloc_pct / 100.0) * regime_scale * learn_mult
        max_profile_cap = equity * (p["max_alloc_pct"] / 100.0) * regime_scale
        spend = min(target_spend, remaining, cash, max_profile_cap)
        spend, cap_note = pipeline.fit_spend(pid, comp, spend, pipeline.cap_base(pid, budget), sc_cfg, exp)
        shares = charges.fit_shares(int(spend / ((comp["price_p"] / 100.0) * fee_mult)), comp["price_p"], int(round(cash * 100)))
        if shares < 1:
            res["skipped"].append({**d, "reason": cap_note or f"insufficient budget/cash (PKR {spend:,.0f})"})
            continue
        actual_val = shares * comp["price_p"] / 100.0
        if cfg.get("min_position") and actual_val < cfg["min_position"]:
            res["skipped"].append({**d, "reason": f"position PKR {actual_val:,.0f} under min position PKR {cfg['min_position']:,.0f}"})
            continue
        why_txt = f"{actor} buy (conf {d['confidence']}% | {arch}): {d['reason'] or 'AI setup'}"
        try:
            t, saved_pl = pipeline.buy(pid, sym, comp, shares, actor, why_txt, sc_cfg, hz, archetype=arch, regime=reg_tag)
            res["trade_ids"].append(t["id"])
            res["bought"].append({
                "symbol": sym,
                "shares": t["shares"],
                "price": t["price"],
                "amount": round(t["shares"] * t["price"], 2),
                "horizon": hz["horizon"],
                "target": saved_pl["target"],
                "stop": saved_pl["stop"],
                "archetype": arch,
                "confidence": d["confidence"],
                "reason": d["reason"],
            })
            remaining = max(0.0, remaining - t["shares"] * t["price"] * fee_mult)
            slots -= 1
            sec_counts[sec_code] = sec_counts.get(sec_code, 0) + 1
            pipeline.bought(exp, comp, t["shares"] * t["price"])
        except trading.OrderError as e:
            res["skipped"].append({**d, "reason": str(e)})

    _save_run(pid, res)
    return res


def _save_run(pid, res):
    db.set_kv(f"gemini_last:{pid}", res)
    hist = list(db.get_kv(f"gemini_history:{pid}", []) or [])
    compact = {
        "ts": res["ts"],
        "model": res.get("model"),
        "stance": res.get("market_stance"),
        "summary": res.get("summary"),
        "bought": len(res.get("bought") or []),
        "sold": len(res.get("sold") or []),
        "skipped": len(res.get("skipped") or []),
    }
    hist = [compact] + hist[: HISTORY_LIMIT - 1]
    db.set_kv(f"gemini_history:{pid}", hist)
    kids = []
    if res.get("summary"):
        kids.append({"t": f"[{res.get('market_stance', 'neutral').upper()}] {res['summary']}", "k": "info"})
    for b in res.get("bought") or []:
        kids.append({"t": f"Bought {b['shares']:,} {b['symbol']} @ PKR {b['price']:,.2f} ({b['confidence']}%): {b['reason']}", "k": "buy"})
    for s in res.get("sold") or []:
        kids.append({"t": f"Sold {s['shares']:,} {s['symbol']} @ PKR {s['price']:,.2f} ({s['confidence']}%): {s['reason']}", "k": "sell"})
    for sk in (res.get("skipped") or [])[:6]:
        kids.append({"t": f"Skipped {sk['action']} {sk['symbol']}: {sk['reason']}", "k": "skip"})
    nb, ns = len(res.get("bought") or []), len(res.get("sold") or [])
    title = (f"Gemini AI: bought {nb}, sold {ns}" if (nb or ns) else f"Gemini AI ({res.get('market_stance', 'neutral')}): no trades")
    db.log_event(pid, "autopilot", title, {"children": kids[:15], "trade_ids": res.get("trade_ids") or []})


# ---------------------------------------------------------------- run & 6x/day scheduler
def run(pid, force=False, slot=None):
    """Execute one full Gemini AI cycle: snapshot -> Gemini API -> guardrail execution."""
    with _guard:
        lk = _locks.setdefault(pid, threading.Lock())
    if not lk.acquire(blocking=False):
        return {"ts": iso(), "bought": [], "sold": [], "skipped": [], "notes": ["Gemini AI is already running on this profile"], "trade_ids": []}
    try:
        cfg = get_cfg(pid)
        if not force and not cfg["on"]:
            return None
        p = trading.get_profile(pid)
        if p["paused"]:
            return {"ts": iso(), "bought": [], "sold": [], "skipped": [], "notes": ["Profile is paused"], "trade_ids": []}
        if not force and p["market_hours_only"] and not market.is_open():
            return {"ts": iso(), "bought": [], "sold": [], "skipped": [], "notes": ["Market closed"], "trade_ids": []}
        snap = build_snapshot(pid)
        decision = call_gemini(snap)
        res = apply_decisions(pid, decision, actor="GEMINI", allow_manual_scope=False, enforce_budget=True)
        if slot:
            db.set_kv(f"gemini_slot:{pid}:{now_pkt().strftime('%Y-%m-%d')}:{slot}", iso())
        return res
    finally:
        lk.release()


def start_background(pid):
    """'Run Gemini AI now' button: returns False if already running."""
    with _guard:
        if pid in _running:
            return False
        _running.add(pid)

    def work():
        try:
            run(pid, force=True)
        except Exception as e:
            log.warning("gemini run failed for profile %s: %s", pid, e)
            err_res = {
                "ts": iso(), "actor": "GEMINI", "model": model_name(), "market_stance": "neutral",
                "summary": "", "bought": [], "sold": [], "held": [], "skipped": [],
                "notes": [str(e)], "trade_ids": [], "error": str(e),
            }
            db.set_kv(f"gemini_last:{pid}", err_res)
            db.log_event(pid, "alert", f"Gemini AI run failed: {e}")
        finally:
            with _guard:
                _running.discard(pid)

    threading.Thread(target=work, daemon=True, name=f"gemini-{pid}").start()
    return True


def due_slot(now=None):
    """Return active scheduled 'HH:MM' slot if now is within [slot, slot + SLOT_GRACE_MIN) on a trading day, else None."""
    now = now or now_pkt()
    if not digest.is_trading_day(now):
        return None
    for slot in scheduled_slots():
        hh, mm = (int(x) for x in slot.split(":"))
        t0 = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if t0 <= now < t0 + timedelta(minutes=SLOT_GRACE_MIN):
            return slot
    return None


def maybe_run(now=None):
    """Called every 60s by scheduler.tick(). Runs Gemini AI up to 6x/day per enabled profile."""
    now = now or now_pkt()
    slot = due_slot(now)
    if not slot or not configured():
        return []
    day = now.strftime("%Y-%m-%d")
    ran = []
    for p in trading.list_profiles():
        pid = p["id"]
        if p["paused"]:
            continue
        cfg = get_cfg(pid)
        if not cfg["on"] or cfg["budget"] <= 0:
            continue
        if db.get_kv(f"gemini_slot:{pid}:{day}:{slot}"):
            continue
        # Mark attempt first so a slow/failed call doesn't hammer the API every 60s inside the same slot
        db.set_kv(f"gemini_slot:{pid}:{day}:{slot}", iso(now))
        try:
            run(pid, force=False, slot=slot)
            ran.append((pid, slot))
        except Exception as e:
            log.warning("gemini scheduled run pid=%s slot=%s failed: %s", pid, slot, e)
            db.log_event(pid, "alert", f"Gemini AI scheduled run ({slot}) failed: {e}")
    return ran


def state(pid):
    from . import asad
    used, n = invested(pid)
    return {
        "config": get_cfg(pid),
        "configured": configured(),
        "model": model_name(),
        "models": list(VALID_MODELS),
        "schedule": ",".join(scheduled_slots()),
        "slots": scheduled_slots(),
        "used": round(used, 2),
        "positions": n,
        "running": pid in _running,
        "last": db.get_kv(f"gemini_last:{pid}", None),
        "history": db.get_kv(f"gemini_history:{pid}", []) or [],
        "managers": asad.managers(pid),
    }
