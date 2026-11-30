"""Flask app: login, CSRF-protected JSON API, single-page dashboard."""
import ipaddress
import logging
import os
import re
import secrets
import time
from functools import wraps
from flask import Flask, jsonify, request, session, redirect, render_template, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from . import config, db, trading, signals, universe, autopilot, scanner, waha, investing, xmlstore, market, psx_source, urls, urlcheck
from .util import pkr, iso, safe_symbol, age_minutes

log = logging.getLogger("psx.web")


def create_app():
    db.init()
    app = Flask(__name__, template_folder="templates")
    key = db.get_kv("flask_secret")
    if not key:
        key = secrets.token_hex(32)
        db.set_kv("flask_secret", key)
    app.secret_key = key
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict", JSON_SORT_KEYS=False,
                      SESSION_COOKIE_SECURE=os.environ.get("PSX_HTTPS") == "1",   # set PSX_HTTPS=1 behind an HTTPS proxy
                      PERMANENT_SESSION_LIFETIME=12 * 3600)
    fails = {}     # ip -> {"n": consecutive failures, "until": lock expiry (epoch seconds)}
    MAX_FAILS, LOCK_SECONDS = 5, 15 * 60

    def is_private(ip):
        try:
            a = ipaddress.ip_address(ip)
            return a.is_private or a.is_loopback
        except ValueError:
            return False

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                                   "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------- auth ----------
    @app.before_request
    def guard():
        if request.endpoint in ("login", "static", "favicon"):
            return
        if not session.get("ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="Not signed in"), 401
            return redirect(url_for("login"))
        if request.method == "POST" and request.path.startswith("/api/"):
            if request.headers.get("X-CSRF") != session.get("csrf"):
                return jsonify(error="Bad CSRF token"), 403

    @app.route("/login", methods=["GET", "POST"])
    def login():
        h = db.get_kv("password_hash")
        ip = request.remote_addr or "?"
        err = None
        if h is None and not is_private(ip):
            return render_template("login.html", first_run=True,
                                   error="The password has not been set yet. Set it from this PC or your local network "
                                         "(or run: python psx_cli.py set-password)."), 403
        rec = fails.get(ip, {"n": 0, "until": 0})
        if request.method == "POST":
            if rec["until"] > time.time():
                mins = int((rec["until"] - time.time()) / 60) + 1
                return render_template("login.html", first_run=h is None,
                                       error=f"Too many wrong attempts. Try again in about {mins} min."), 429
            pw = request.form.get("password", "")
            if h is None:
                if len(pw) < 8:
                    err = "Choose a password of at least 8 characters."
                else:
                    db.set_kv("password_hash", generate_password_hash(pw))
                    h = db.get_kv("password_hash")
            if not err and check_password_hash(h, pw):
                fails.pop(ip, None)
                session.clear()
                session.permanent = True
                session["ok"] = True
                session["csrf"] = secrets.token_hex(16)
                return redirect(url_for("index"))
            if not err:
                rec["n"] += 1
                if rec["n"] >= MAX_FAILS:
                    rec = {"n": 0, "until": time.time() + LOCK_SECONDS}
                    log.warning("Login locked for %s after repeated failures", ip)
                fails[ip] = rec
                time.sleep(0.8)     # slow down guessing
                err = "Wrong password."
        return render_template("login.html", first_run=h is None, error=err)

    @app.route("/favicon.ico")
    def favicon():
        return "", 204

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    def index():
        return render_template("index.html", csrf=session["csrf"])

    def api(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            try:
                return jsonify(fn(*a, **kw))
            except (trading.OrderError, waha.WahaError, ValueError, KeyError) as e:
                return jsonify(error=str(e)), 400
            except Exception as e:
                log.exception("API error")
                return jsonify(error=f"Server error: {e}"), 500
        return wrapper

    def body():
        return request.get_json(silent=True) or {}

    # ---------- discovery ----------
    @app.get("/api/opportunities")
    @api
    def opportunities():
        islamic = request.args.get("islamic") == "1"
        rows = db.rows("SELECT * FROM companies ORDER BY symbol")
        maps = {m["symbol"]: m for m in db.rows("SELECT * FROM symbol_map")}
        out = []
        for c in rows:
            if islamic and c["shariah"] != "Islamic":
                continue
            s = signals.best(c["symbol"]) or {}
            slug = maps.get(c["symbol"], {}).get("slug")
            out.append({
                "symbol": c["symbol"], "name": c["name"], "price": pkr(c["price_p"]), "change_pct": c["change_pct"],
                "volatility": round(c["volatility"], 2) if c["volatility"] is not None else None,
                "tier": c["tier"], "shariah": c["shariah"], "bars": c["bars"],
                "verdict": s.get("verdict"), "signal_source": s.get("source"), "signal_ts": s.get("ts"),
                "rsi": s.get("rsi"), "macd": s.get("macd"), "ma_buy": s.get("ma_buy"), "ma_sell": s.get("ma_sell"),
                "reliable": s.get("reliable", 0),
                "investing_url": investing.technical_url(slug) if slug else None,
                "mapped": bool(slug),
            })
        return {"companies": out, "macro": universe.macro_strip(), "status": universe.status(),
                "kmiall_loaded": db.get_kv("kmiall_loaded", False)}

    @app.post("/api/signal/refresh")
    @api
    def refresh_signal():
        sym = safe_symbol(body().get("symbol"))
        s = signals.get_signal(sym, force=True)
        return {"signal": s}

    @app.post("/api/universe/refresh")
    @api
    def refresh_universe():
        import threading
        if universe.status().get("running"):
            return {"started": False, "message": "Already running"}
        threading.Thread(target=lambda: _safe(universe.refresh_universe), daemon=True).start()
        return {"started": True}

    def _safe(fn):
        try:
            fn()
        except Exception as e:
            log.warning("%s: %s", fn.__name__, e)

    # ---------- profiles ----------
    @app.get("/api/profiles")
    @api
    def profiles():
        out = []
        for p in trading.list_profiles():
            out.append({**{k: p[k] for k in ("id", "name", "shariah_only", "paused", "autopilot_on", "interval_min",
                                             "max_profit_pct", "max_loss_pct", "max_alloc_pct", "market_hours_only",
                                             "whatsapp_on", "manage_manual", "last_run", "next_run", "last_wa", "epoch")},
                        "start_cash": pkr(p["start_cash_p"]), "cash": pkr(p["cash_p"]),
                        "watchlist": trading.watchlist(p["id"])})
        return {"profiles": out}

    @app.post("/api/profiles")
    @api
    def create_profile():
        b = body()
        pid = trading.create_profile(b.get("name"), float(b.get("budget") or 0), bool(b.get("shariah_only")))
        return {"id": pid}

    @app.post("/api/profiles/<int:pid>/update")
    @api
    def update_profile(pid):
        trading.update_profile(pid, body())
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/pause")
    @api
    def pause(pid):
        trading.update_profile(pid, {"paused": 1})
        db.log_event(pid, "profile", "Paused")
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/resume")
    @api
    def resume(pid):
        trading.update_profile(pid, {"paused": 0})
        db.log_event(pid, "profile", "Resumed")
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/reset")
    @api
    def reset(pid):
        trading.reset_profile(pid)
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/watch")
    @api
    def watch(pid):
        b = body()
        trading.watch(pid, b.get("symbol"), bool(b.get("on", True)))
        return {"ok": True}

    # ---------- orders & portfolio ----------
    @app.post("/api/orders")
    @api
    def order():
        b = body()
        t = trading.place_order(int(b["profile_id"]), b["symbol"], b["side"], b["shares"], "MANUAL", b.get("reason", ""))
        return {"trade": t}

    @app.get("/api/portfolio/<int:pid>")
    @api
    def portfolio(pid):
        return trading.portfolio(pid)

    @app.get("/api/trades/<int:pid>")
    @api
    def trades(pid):
        return {"trades": trading.trade_history(pid, request.args.get("all") == "1"),
                "events": db.rows("SELECT ts,kind,message FROM events WHERE profile_id=? ORDER BY id DESC LIMIT 60", (pid,))}

    @app.get("/api/news/<symbol>")
    @api
    def news(symbol):
        items, fetched = xmlstore.load_news(safe_symbol(symbol))
        return {"items": items, "fetched": fetched}

    # ---------- autopilot / WhatsApp ----------
    @app.post("/api/autopilot/run")
    @api
    def run_now():
        return autopilot.run_cycle(int(body()["profile_id"]), force=True)

    @app.post("/api/whatsapp/send")
    @api
    def wa_send():
        n = waha.notify(int(body()["profile_id"]), "manual")
        return {"sent": True, "messages": n}

    @app.post("/api/whatsapp/test")
    @api
    def wa_test():
        waha.send_text("PSX Advisor: WAHA connection test OK.")
        return {"sent": True}

    # ---------- auto-buy scanner ----------
    @app.get("/api/scan/<int:pid>")
    @api
    def scan_state(pid):
        trading.get_profile(pid)
        return scanner.state(pid)

    @app.post("/api/scan/<int:pid>/config")
    @api
    def scan_config(pid):
        return {"config": scanner.set_cfg(pid, body())}

    @app.post("/api/scan/<int:pid>/run")
    @api
    def scan_run(pid):
        trading.get_profile(pid)
        if scanner.get_cfg(pid)["budget"] <= 0:
            raise ValueError("Enter a spending limit first and press Save")
        return {"started": scanner.start_background(pid, force=True)}

    @app.get("/api/whatsapp/groups")
    @api
    def wa_groups():
        return {"groups": waha.list_groups()}

    @app.post("/api/whatsapp/group/resolve")
    @api
    def wa_group_resolve():
        return waha.resolve_invite(body().get("link"))

    @app.post("/api/whatsapp/group/join")
    @api
    def wa_group_join():
        gid = waha.join_group(body().get("link"))
        return {"id": gid}

    @app.post("/api/whatsapp/group/save")
    @api
    def wa_group_save():
        b = body()
        gid = waha.check_group_id(b.get("id")) if b.get("id") else ""
        db.set_setting("waha_group_id", gid)
        db.set_setting("waha_group_name", (b.get("name") or "")[:80] if gid else "")
        return {"ok": True, "id": gid}

    # ---------- settings & mapping ----------
    SECRET = {"waha_api_key"}

    @app.get("/api/settings")
    @api
    def get_settings():
        s = db.all_settings()
        for k in SECRET:
            s[k] = "********" if s.get(k) else ""
        return {"settings": s, "market_open": market.is_open(),
                "defaults": {"market_windows": config.DEFAULT_SETTINGS["market_windows"]}}

    @app.post("/api/settings")
    @api
    def set_settings():
        for k, v in body().items():
            if k in SECRET and v == "********":
                continue
            if k == "waha_number" and v:
                v = waha.normalize_number(v)
            if k == "waha_group_id" and v:
                v = waha.check_group_id(v)
            if k == "waha_url" and v and not re.match(r"^https?://", v):
                raise ValueError("WAHA URL must start with http:// or https://")
            if k in config.DEFAULT_SETTINGS:
                dv = config.DEFAULT_SETTINGS[k]
                if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                    v = type(dv)(v)
                db.set_setting(k, v)
        return {"ok": True}

    @app.get("/api/status")
    @api
    def status():
        b = investing.blocked_until()
        return {"universe": universe.status(), "last_quotes": db.get_kv("last_quotes_at"),
                "investing_blocked_until": iso(b) if b and investing.is_blocked() else None,
                "investing_block_reason": db.get_kv("investing_block_reason", "") if investing.is_blocked() else "",
                "investing_last_ok": db.get_kv("investing_last_ok"), "market_open": market.is_open(),
                "demo": config.demo_mode(),
                "companies": db.row("SELECT COUNT(*) n FROM companies")["n"]}

    @app.get("/api/symbolmap")
    @api
    def symbolmap():
        q = (request.args.get("q") or "").strip().lower()
        flt = request.args.get("filter") or "all"
        maps = {m["symbol"]: m for m in db.rows("SELECT * FROM symbol_map")}
        held = {r["symbol"] for r in db.rows("SELECT DISTINCT symbol FROM holdings UNION SELECT DISTINCT symbol FROM watchlist")}
        out = []
        for c in db.rows("SELECT symbol,name,price_p,in_kse100,in_kse30,in_kmi30,in_psxdiv20 FROM companies ORDER BY symbol"):
            m = maps.get(c["symbol"])
            row = {"symbol": c["symbol"], "name": c["name"], "price": pkr(c["price_p"]), "held": c["symbol"] in held,
                   "slug": m["slug"] if m else None, "verified": bool(m and m["verified"]), "manual": bool(m and m["manual"]),
                   "url": investing.technical_url(m["slug"]) if m else None,
                   "indexed": bool(c["in_kse100"] or c["in_kse30"] or c["in_kmi30"] or c["in_psxdiv20"])}
            if q and q not in c["symbol"].lower() and q not in (c["name"] or "").lower():
                continue
            if flt == "missing" and row["slug"]:
                continue
            if flt == "unverified" and (not row["slug"] or row["verified"]):
                continue
            if flt == "manual" and not row["manual"]:
                continue
            if flt == "attention" and not (row["held"] and not row["verified"]):
                continue
            out.append(row)
        return {"map": out[:600], "total": len(out), "mapped": sum(1 for m in maps.values()),
                "verified": sum(1 for m in maps.values() if m["verified"])}

    @app.get("/api/symbolmap/suggest")
    @api
    def map_suggest():
        sym = safe_symbol(request.args.get("symbol"))
        try:
            if request.args.get("refresh") == "1":
                investing._components(force=True)
            return investing.suggestions(sym)
        except investing.Blocked as e:
            raise ValueError(f"Investing.com is blocking requests right now: {e}")

    @app.post("/api/symbolmap/test")
    @api
    def map_test():
        sym = safe_symbol(body().get("symbol"))
        if not db.row("SELECT 1 FROM symbol_map WHERE symbol=?", (sym,)):
            return {"ok": False, "message": "No Investing.com page is set for this symbol yet."}
        try:
            p = investing.technical_for(sym)
        except investing.Blocked as e:
            return {"ok": False, "message": f"Investing.com is blocking requests right now: {e}"}
        except (investing.ParseError, investing.FetchError, investing.NoMapping) as e:
            return {"ok": False, "message": str(e)}
        ver = bool((db.row("SELECT verified FROM symbol_map WHERE symbol=?", (sym,)) or {}).get("verified"))
        return {"ok": True, "verified": ver, "ticker": p.get("ticker"), "verdict": p["verdict"], "rsi": p["rsi"],
                "message": "Page found and its ticker matches." if ver else
                "Page found, but its ticker was not visible, so it could not be confirmed to be this company."}

    @app.post("/api/symbolmap/clear")
    @api
    def map_clear():
        sym = safe_symbol(body().get("symbol"))
        with db.tx() as c:
            c.execute("DELETE FROM symbol_map WHERE symbol=?", (sym,))
        db.set_kv("map_rejected:" + sym, [])
        return {"ok": True}

    @app.post("/api/symbolmap/autofill")
    @api
    def map_autofill():
        try:
            investing._components()
            mapped, unmatched = investing.auto_map_all()
        except investing.Blocked as e:
            return {"ok": False, "message": f"Investing.com is blocking requests right now: {e}"}
        except Exception as e:
            return {"ok": False, "message": f"Could not load the Investing.com components lists: {e}"}
        return {"ok": True, "mapped": mapped, "unmatched": unmatched[:200], "unmatched_count": len(unmatched)}

    # ---------- URL manager ----------
    @app.get("/api/urls")
    @api
    def url_list():
        return {"urls": urls.listing(), "allowed_hosts": sorted(urls.ALLOWED_HOSTS)}

    @app.post("/api/urls")
    @api
    def url_save():
        b = body()
        return {"url": urls.set_override(b.get("id"), b.get("url"))}

    @app.post("/api/urls/reset")
    @api
    def url_reset():
        urls.reset(body().get("id"))
        return {"ok": True}

    @app.post("/api/urls/test")
    @api
    def url_test():
        sid = body().get("id")
        if sid not in urls.BY_ID:
            raise ValueError("Unknown URL id")
        return urlcheck.check(sid)

    @app.post("/api/symbolmap")
    @api
    def set_map():
        b = body()
        sym = safe_symbol(b.get("symbol"))
        if not db.row("SELECT 1 FROM companies WHERE symbol=?", (sym,)):
            raise ValueError(f"{sym} is not in the discovered universe")
        raw = (b.get("url") or b.get("slug") or "").strip()
        if raw.startswith("http"):
            m = re.fullmatch(r"https://(?:[a-z]{2,3}\.|www\.)?investing\.com/equities/([a-z0-9\-_.]+?)(?:-technical|-news)?/?(?:\?.*)?", raw)
            if not m:
                raise ValueError("Only https://www.investing.com/equities/<name> URLs are accepted")
            raw = m.group(1)
        investing.set_mapping(sym, raw, verified=0, manual=1)
        return {"ok": True}

    @app.post("/api/companies/custom")
    @api
    def custom_company():
        """'Add custom company URL': link an Investing.com equity page to a PSX symbol and verify it."""
        b = body()
        sym = safe_symbol(b.get("symbol"))
        if not db.row("SELECT 1 FROM companies WHERE symbol=?", (sym,)):
            raise ValueError(f"{sym} is not a discovered PSX company. Run discovery, or use universe=all in settings.")
        url = (b.get("url") or "").strip()
        m = re.fullmatch(r"https://(?:[a-z]{2,3}\.|www\.)?investing\.com/equities/([a-z0-9\-_.]+?)(?:-technical|-news)?/?(?:\?.*)?", url)
        if not m:
            raise ValueError("Only https://www.investing.com/equities/<name> URLs are accepted")
        investing.set_mapping(sym, m.group(1), verified=0, manual=1)
        res = {"ok": True, "mapped": m.group(1)}
        if b.get("profile_id"):
            trading.watch(int(b["profile_id"]), sym, True)
        try:
            s = signals.get_signal(sym, force=True)
            res["signal"] = s
        except Exception as e:
            res["warning"] = str(e)
        return res

    return app
