"""Flask app: login, CSRF-protected JSON API, single-page dashboard."""
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import time

# Windows Registry often maps .js to text/plain, which browsers refuse to execute under X-Content-Type-Options: nosniff
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
from functools import wraps
from flask import Response, Flask, send_file, jsonify, request, session, redirect, render_template, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from . import auto_learner, backup, dayscore, gemini_trader, nccpl, push, investing_engine, charges, performance, pricealerts, uploads, config, db, trading, ranges, agents, signals, universe, autopilot, scanner, timeline, ledger, mobile, waha, investing, xmlstore, market, psx_source, urls, urlcheck, symbol_catalog, stockview, health, risk, topstocks, digest, asad, priceorders, ticket, horizon, pipeline, history
from .util import pkr, iso, safe_symbol, age_minutes, to_p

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
        if request.path.endswith(".js") and resp.status_code == 200:
            resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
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
        if request.endpoint in ("login", "static", "favicon") or request.path.startswith("/api/m/"):
            return                                   # /api/m/ has its own bearer-token check (view-only or trade scope)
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
        pid = request.args.get("profile_id", type=int)
        hz_all = horizon.classify_all(scanner.get_cfg(pid) if pid else None)
        extra = topstocks.table_rows()
        zones = dayscore.zones()
        out = []
        for c in rows:
            if islamic and c["shariah"] != "Islamic":
                continue
            s = signals.best(c["symbol"]) or {}
            slug = maps.get(c["symbol"], {}).get("slug")
            out.append({
                "symbol": c["symbol"], "name": c["name"], "price": pkr(c["price_p"]), "change_pct": c["change_pct"], "volume": c["volume"],
                "volatility": round(c["volatility"], 2) if c["volatility"] is not None else None,
                "tier": c["tier"], "shariah": c["shariah"], "bars": c["bars"],
                "verdict": s.get("verdict"), "signal_source": s.get("source"), "signal_ts": s.get("ts"),
                "rsi": s.get("rsi"), "macd": s.get("macd"), "ma_buy": s.get("ma_buy"), "ma_sell": s.get("ma_sell"),
                "reliable": s.get("reliable", 0),
                "investing_url": investing.technical_url(slug) if slug else None,
                "mapped": bool(slug), "hz": (horizon.align(hz_all[c["symbol"]], s.get("verdict")) if hz_all.get(c["symbol"]) else None),
                **(extra.get(c["symbol"]) or {}), "zone": zones.get(c["symbol"]),
            })
        return {"companies": out, "macro": universe.macro_strip(), "status": universe.status(),
                "kmiall_loaded": db.get_kv("kmiall_loaded", False), "research": dayscore.research_queue()}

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
                                             "whatsapp_on", "manage_manual", "keep_if_strong", "trail_pct", "last_run", "next_run", "last_wa", "epoch")},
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
        b = body()
        before = trading.get_profile(pid)
        trading.update_profile(pid, b)
        after = trading.get_profile(pid)
        labels = {"autopilot_on": "Autopilot", "interval_min": "Check every (min)", "max_profit_pct": "Max profit %", "max_loss_pct": "Max loss %",
                  "max_alloc_pct": "Max per stock %", "market_hours_only": "Only during market hours", "whatsapp_on": "WhatsApp each cycle",
                  "manage_manual": "Manage my manual positions", "shariah_only": "Shariah-only",
                  "keep_if_strong": "Keep at max profit while STRONG BUY", "trail_pct": "Protect gains (points below the high)"}
        ch = []
        for k, lab in labels.items():
            if k in b and before[k] != after[k]:
                f = (lambda v: ("ON" if v else "OFF")) if k in ("autopilot_on", "market_hours_only", "whatsapp_on", "manage_manual", "shariah_only", "keep_if_strong") else (lambda v: f"{v:g}")
                ch.append({"t": f"{lab}: {f(before[k])} -> {f(after[k])}", "k": "info"})
        if ch:
            db.log_event(pid, "user", "Changed autopilot settings", {"children": ch})
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/pause")
    @api
    def pause(pid):
        trading.update_profile(pid, {"paused": 1})
        db.log_event(pid, "user", "Paused the profile (automatic trading stops; manual orders still work)")
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/resume")
    @api
    def resume(pid):
        trading.update_profile(pid, {"paused": 0})
        db.log_event(pid, "user", "Resumed the profile")
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/reset")
    @api
    def reset(pid):
        trading.reset_profile(pid)
        return {"ok": True}

    @app.post("/api/profiles/<int:pid>/delete")
    @api
    def delete_profile(pid):
        return trading.delete_profile(pid)

    @app.post("/api/profiles/<int:pid>/watch")
    @api
    def watch(pid):
        b = body()
        trading.watch(pid, b.get("symbol"), bool(b.get("on", True)))
        db.log_event(pid, "user", f"{'Added' if b.get('on', True) else 'Removed'} {safe_symbol(b.get('symbol'))} {'to' if b.get('on', True) else 'from'} the watchlist")
        return {"ok": True}

    # ---------- orders & portfolio ----------
    @app.post("/api/orders")
    @api
    def order():
        b = body()
        stop = None if b.get("stop") in (None, "") else to_p(float(b["stop"]))
        target = None if b.get("target") in (None, "") else to_p(float(b["target"]))
        reason = b.get("reason", "") or (f"Trade ticket: stop PKR {float(b['stop']):,.2f}" + (f", target PKR {float(b['target']):,.2f}" if target else "") if stop else "")
        t = trading.place_order(int(b["profile_id"]), b["symbol"], b["side"], b["shares"], "MANUAL", reason, stop_p=stop, target_p=target,
                                horizon=b.get("horizon") or None, trail_pct=b.get("trail") or None)
        return {"trade": t}

    @app.post("/api/holdings/plan")
    @api
    def holding_plan():
        """Give an open position the exit plan of a horizon (blank = the one the engine picks): target, stop-loss and, for medium and long, a trailing stop."""
        b = body()
        pid = int(b["profile_id"])
        return {"plan": trading.set_plan(pid, b["symbol"], b.get("horizon") or None, scanner.get_cfg(pid))}

    @app.get("/api/horizon/<symbol>")
    @api
    def horizon_cards(symbol):
        """The three horizon cards of a stock: set-up or watching, why, buy trigger, sell target and stop-loss. profile_id applies that profile's plan numbers."""
        pid = request.args.get("profile_id", type=int)
        return horizon.classify(safe_symbol(symbol), cfg=scanner.get_cfg(pid) if pid else None, fetch_fund=request.args.get("refresh") == "1")

    @app.get("/api/history/backfill")
    @api
    def backfill_status():
        return history.backfill_state()

    @app.post("/api/history/backfill")
    @api
    def backfill_start():
        """Fetch the full daily history from the PSX data portal. Default: stocks with under 200 stored days; {"all": true} does every stock."""
        b = body()
        syms = [safe_symbol(x) for x in b.get("symbols") or []] or None
        started = history.start_backfill(syms, only_short=not b.get("all"))
        return {"started": started, "state": history.backfill_state()}

    @app.get("/api/pipeline/<int:pid>")
    @api
    def pipeline_status(pid):
        return pipeline.status(pid)

    @app.get("/api/ticket/<symbol>")
    @api
    def trade_ticket(symbol):
        """The guided buy ticket: levels, sizing for 0.5 / 1 / 2% risk, order value, max loss and coaching warnings. Places nothing."""
        pid = request.args.get("profile_id", type=int)
        if not pid:
            raise ValueError("profile_id is required")
        a = request.args
        return ticket.plan(pid, safe_symbol(symbol), shares=a.get("shares"), risk_pct=a.get("risk_pct"), stop=a.get("stop"), target=a.get("target"))

    # ---------- price orders (buy/sell when the price reaches a level; manual trading) ----------
    @app.get("/api/priceorders/<int:pid>")
    @api
    def po_list(pid):
        return {"orders": priceorders.list_orders(pid, request.args.get("status", "waiting"))}

    @app.get("/api/priceorders/range/<symbol>")
    @api
    def po_range(symbol):
        return priceorders.range_info(symbol)

    @app.post("/api/priceorders/check")
    @api
    def po_check():
        b = body()
        return priceorders.check(int(b["profile_id"]), b["symbol"], b["side"], b["shares"], b["price"])

    @app.post("/api/priceorders")
    @api
    def po_create():
        b = body()
        return priceorders.create(int(b["profile_id"]), b["symbol"], b["side"], b["shares"], b["price"], confirm=bool(b.get("confirm")), source="dashboard", reason=b.get("reason", ""))

    @app.post("/api/priceorders/<int:pid>/<int:oid>/cancel")
    @api
    def po_cancel(pid, oid):
        return {"order": priceorders.cancel(pid, oid)}

    @app.get("/api/portfolio/<int:pid>")
    @api
    def portfolio(pid):
        from .agents import watch
        pf = risk.annotate(trading.portfolio(pid), trading.get_profile(pid)["max_alloc_pct"])
        pf["agent_watch"] = watch.light(pid)
        pf["managers"] = asad.managers(pid, pf)
        return pf

    @app.get("/api/realized/<int:pid>")
    @api
    def realized(pid):
        return trading.realized_report(pid, request.args.get("date") or None)

    @app.get("/api/performance/<int:pid>")
    @api
    def performance_(pid):
        return performance.series(pid, request.args.get("period") or "day")

    @app.get("/api/performance/<int:pid>/weekly")
    @api
    def performance_weekly(pid):
        return performance.weekly_summary(pid, request.args.get("weeks", 12, type=int))

    @app.get("/api/trades/<int:pid>")
    @api
    def trades(pid):
        return {"trades": trading.trade_history(pid, request.args.get("all") == "1"),
                "events": db.rows("SELECT ts,kind,message FROM events WHERE profile_id=? AND kind<>'notice' ORDER BY id DESC LIMIT 60", (pid,))}

    @app.get("/api/news/<symbol>")
    @api
    def news(symbol):
        items, fetched = xmlstore.load_news(safe_symbol(symbol))
        return {"items": items, "fetched": fetched}

    # ---------- autopilot / WhatsApp ----------
    @app.post("/api/autopilot/run")
    @api
    def run_now():
        pid = int(body()["profile_id"])
        db.log_event(pid, "user", "Pressed 'Run autopilot now'")
        return autopilot.run_cycle(pid, force=True)

    @app.post("/api/whatsapp/send")
    @api
    def wa_send():
        pid = int(body()["profile_id"])
        n = waha.notify(pid, "manual")
        db.log_event(pid, "user", "Sent a portfolio snapshot to WhatsApp")
        return {"sent": True, "messages": n}

    @app.post("/api/whatsapp/test")
    @api
    def wa_test():
        n = waha.send_text("PSX Advisor: WAHA connection test OK.")
        return {"sent": True}

    # ---------- 3x daily WhatsApp updates (morning, midday, day end + summary) ----------
    @app.get("/api/digest")
    @api
    def digest_info():
        k = request.args.get("kind", "start")
        if k not in digest.KINDS:
            raise ValueError("kind must be start, mid, or end")
        return {"status": digest.status(), "preview": digest.preview(k)}

    @app.post("/api/digest/send")
    @api
    def digest_send():
        k = body().get("kind", "start")
        if k not in digest.KINDS:
            raise ValueError("kind must be start, mid, or end")
        digest.send_test(k)
        return {"sent": True}

    # ---------- auto-buy scanner ----------
    @app.get("/api/scan/<int:pid>")
    @api
    def scan_state(pid):
        trading.get_profile(pid)
        return scanner.state(pid)

    # ---------- optional agents ----------
    @app.get("/api/agents")
    @api
    def agents_list():
        return {"agents": agents.list_agents()}

    @app.post("/api/agents/run")
    @api
    def agents_run():
        b = body()
        sym = (b.get("symbol") or "").strip()
        if not sym:
            raise ValueError("Enter a stock symbol")
        params = {}
        if b.get("strategy"):
            params["strategy"] = b["strategy"]
        if b.get("stop_loss_pct") not in (None, ""):
            params["stop_loss_pct"] = float(b["stop_loss_pct"])
        params["force"] = bool(b.get("force"))
        try:
            r = agents.run(b.get("agent") or "pybroker", sym, **params)
        except agents.AgentError as e:
            raise ValueError(str(e))
        db.log_event(0, "user", f"Asked the {r['agent']} agent about {r['symbol']}: {r['verdict']} (score {r['score']:g})")
        return r

    # ---------- agent watch: which of my stocks the agent looks after ----------
    @app.get("/api/agents/watch/<int:pid>")
    @api
    def watch_get(pid):
        from .agents import watch
        pf = risk.annotate(trading.portfolio(pid), trading.get_profile(pid)["max_alloc_pct"])
        return watch.overview(pid, pf["holdings"])

    @app.post("/api/agents/watch/<int:pid>")
    @api
    def watch_set(pid):
        from .agents import watch
        trading.get_profile(pid)
        return {"config": watch.set_config(pid, body())}

    @app.post("/api/agents/watch/<int:pid>/run")
    @api
    def watch_run(pid):
        from .agents import watch
        trading.get_profile(pid)
        return {"started": watch.start(pid, force=bool(body().get("force")))}

    # ---------- Asad: invests with his own budget, next to Auto-buy ----------
    @app.get("/api/asad/<int:pid>")
    @api
    def asad_get(pid):
        trading.get_profile(pid)
        return asad.state(pid)

    @app.post("/api/asad/<int:pid>")
    @api
    def asad_set(pid):
        return {"config": asad.set_cfg(pid, body()), "managers": asad.managers(pid)}

    @app.post("/api/asad/<int:pid>/run")
    @api
    def asad_run(pid):
        trading.get_profile(pid)
        if not asad.get_cfg(pid)["on"]:
            raise ValueError("Turn Asad on and give him a budget first")
        return {"started": asad.start_background(pid)}

    # ---------- Gemini AI autonomous portfolio manager ----------
    @app.get("/api/gemini/<int:pid>")
    @api
    def gemini_get(pid):
        trading.get_profile(pid)
        return gemini_trader.state(pid)

    @app.post("/api/gemini/<int:pid>")
    @api
    def gemini_set(pid):
        cfg = gemini_trader.set_cfg(pid, body())
        return {**gemini_trader.state(pid), "config": cfg}

    @app.post("/api/gemini/<int:pid>/run")
    @api
    def gemini_run(pid):
        trading.get_profile(pid)
        if not gemini_trader.configured():
            raise ValueError("Add your Gemini API key and press Save first")
        if gemini_trader.get_cfg(pid)["budget"] <= 0:
            raise ValueError("Enter a budget (PKR) for Gemini AI and press Save first")
        return {"started": gemini_trader.start_background(pid)}

    @app.get("/api/gemini/<int:pid>/snapshot")
    @api
    def gemini_snapshot(pid):
        trading.get_profile(pid)
        return gemini_trader.build_snapshot(pid)

    @app.get("/api/gemini/models")
    @api
    def gemini_models():
        return {"models": gemini_trader.list_models(), "current": gemini_trader.model_name()}

    @app.get("/api/gemini/<int:pid>/activity")
    @api
    def gemini_activity(pid):
        flt = request.args.get("action") or "all"
        lim = max(10, min(int(request.args.get("limit") or 60), 200))
        return gemini_trader.activity_log(pid, action_filter=flt, limit=lim)

    @app.post("/api/gemini/<int:pid>/reflect")
    @api
    def gemini_reflect(pid):
        trading.get_profile(pid)
        return {"memory": gemini_trader.reflect(pid)}

    # ---------- data problems (the alert box) ----------
    @app.get("/api/alerts")
    @api
    def alerts_get():
        pid = request.args.get("profile_id", type=int)
        if pid:
            trading.get_profile(pid)
        return {"alerts": health.alerts(pid), "checked": iso()}

    @app.post("/api/alerts/retry")
    @api
    def alerts_retry():
        """Try the failed fetches again right now, then return the fresh alert list."""
        import threading
        pid = body().get("profile_id")
        tried = []
        try:
            universe.refresh_quotes()
            tried.append("prices")
        except Exception as e:
            tried.append(f"prices failed: {str(e)[:120]}")
        st = universe.status()
        if (st.get("ok") is False or health._rec("psx_discovery").get("count")) and not st.get("running"):
            threading.Thread(target=lambda: _safe(universe.refresh_universe), daemon=True).start()
            tried.append("market refresh started in the background")
        if any(a["id"] == "macro" for a in health.alerts(None)):
            try:
                universe.refresh_macro()
                tried.append("indices")
            except Exception as e:
                tried.append(f"indices failed: {str(e)[:80]}")
        return {"alerts": health.alerts(int(pid) if pid else None), "tried": tried, "checked": iso()}

    # ---------- range guide (day range, 52-week range) ----------
    @app.get("/api/ranges/<int:pid>")
    @api
    def range_guide(pid):
        sym = (request.args.get("symbol") or "").strip()
        if not sym:
            raise ValueError("Enter a stock symbol")
        return ranges.guide(pid, sym, force=request.args.get("refresh") == "1",
                            max_profit=request.args.get("max_profit"), max_loss=request.args.get("max_loss"))

    @app.get("/api/dayrange/<int:pid>")
    @api
    def day_range(pid):
        return ranges.today(pid)

    # ---------- mobile app access ----------
    mobile.register(app)

    @app.get("/api/mobile/tokens")
    @api
    def mobile_tokens():
        return {"tokens": mobile.list_tokens()}

    @app.post("/api/mobile/tokens")
    @api
    def mobile_token_create():
        return mobile.create_token(body().get("name"), body().get("scope") or "read")

    @app.get("/api/mobile/catalog")
    @api
    def mobile_catalog():
        return {"base_path": mobile.BASE_PATH, "version": mobile.API_VERSION, "endpoints": mobile.CATALOG, "orders_per_minute": mobile.ORDERS_PER_MINUTE}

    @app.get("/api/mobile/endpoints.<fmt>")
    def mobile_endpoints(fmt):
        base = (request.args.get("base") or request.host_url).strip()
        try:
            if not re.match(r"^https?://[^\s/]+(/[^\s]*)?$", base):
                raise ValueError("base must look like http://192.168.10.4:8501")
            text, mime, name = mobile.export_endpoints(fmt, base)
        except ValueError as e:
            return jsonify(error=str(e)), 400
        return Response(text, mimetype=mime, headers={"Content-Disposition": "{}; filename={}".format("inline" if request.args.get("view") else "attachment", name)})

    @app.get("/api/uploads")
    @api
    def uploads_devices():
        return uploads.devices()

    @app.get("/api/uploads/<mobile_id>")
    @api
    def uploads_files(mobile_id):
        return uploads.list_files(uploads.check_mobile_id(mobile_id), 200, 0)

    @app.get("/api/uploads/<mobile_id>/<name>")
    def uploads_file(mobile_id, name):
        try:
            p, f = uploads.file_path(uploads.check_mobile_id(mobile_id), name)
        except uploads.UploadError as e:
            return jsonify(error=str(e)), e.status
        r = send_file(p, mimetype=f["mime"], conditional=True, download_name=f["original"] or f["name"])
        r.headers["X-Content-Type-Options"] = "nosniff"
        return r

    @app.get("/api/price-alerts")
    @api
    def price_alerts_all():
        return {"alerts": pricealerts.list_alerts(None, request.args.get("status") or "all", 200)}

    @app.get("/api/mobile/openapi.json")
    def mobile_openapi():
        return Response(json.dumps(mobile.openapi(request.host_url), indent=1), mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=psx_mobile_api_openapi.json"})

    @app.post("/api/mobile/tokens/revoke")
    @api
    def mobile_token_revoke():
        mobile.revoke_token(int(body().get("id")))
        return {"ok": True}

    # ---------- ledger ----------
    @app.get("/api/ledger/<int:pid>")
    @api
    def ledger_get(pid):
        lim = max(10, min(int(request.args.get("limit") or 100), 500))
        out = ledger.entries(pid, request.args.get("filter") or "all", lim, request.args.get("before") or None)
        if not request.args.get("before"):
            out["summary"] = ledger.summary(pid)
        return out

    @app.get("/api/ledger/<int:pid>/export.csv")
    def ledger_csv(pid):
        try:
            name, text = ledger.export_csv(pid)
        except trading.OrderError as e:
            return jsonify(error=str(e)), 400
        safe = "".join(ch if ch.isalnum() else "_" for ch in name)[:40] or "profile"
        return Response("\ufeff" + text, mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="ledger_{safe}.csv"'})

    @app.post("/api/ledger/<int:pid>/deposit")
    @api
    def ledger_deposit(pid):
        b = body()
        ledger.deposit(pid, b.get("amount"), b.get("note", ""))
        return {"summary": ledger.summary(pid)}

    @app.post("/api/ledger/<int:pid>/withdraw")
    @api
    def ledger_withdraw(pid):
        b = body()
        ledger.withdraw(pid, b.get("amount"), b.get("note", ""))
        return {"summary": ledger.summary(pid)}

    @app.get("/api/timeline/<int:pid>")
    @api
    def timeline_get(pid):
        flt = request.args.get("filter") or "all"
        if flt not in ("all", "you", "autopilot", "system", "trades"):
            raise ValueError("Unknown filter")
        lim = max(10, min(int(request.args.get("limit") or 60), 200))
        out = timeline.build(pid, flt, lim, request.args.get("before") or None)
        if not request.args.get("before"):
            out["now"] = timeline.now_status(pid)
        return out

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
        started = scanner.start_background(pid, force=True)
        if started:
            db.log_event(pid, "user", "Pressed 'Scan & buy now'")
        return {"started": started}

    # ---------- self-learning auto-buy & diagnostic tuning log ----------
    @app.get("/api/learner/<int:pid>")
    @api
    def learner_dashboard(pid):
        return auto_learner.dashboard(pid)

    @app.get("/api/learner/<int:pid>/tuning-log.md")
    def learner_tuning_log(pid):
        try:
            p = trading.get_profile(pid)
            md = auto_learner.tuning_log_markdown(pid)
        except (trading.OrderError, ValueError, KeyError) as e:
            return jsonify(error=str(e)), 400
        safe = "".join(ch if ch.isalnum() else "-" for ch in (p.get("name") or "profile")).strip("-")[:32] or "profile"
        day = iso()[:10]
        return Response(
            md,
            mimetype="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="psx-ai-tuning-log-{safe}-{day}.md"'},
        )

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

    def _rec_view(r):
        return {**r, "display": ("+" + r["id"].split("@")[0]) if r["kind"] == "number" else (r["label"] or r["id"])}

    @app.get("/api/whatsapp/recipients")
    @api
    def wa_recipients():
        lst = waha.recipients()
        return {"recipients": [_rec_view(r) for r in lst], "active": sum(1 for r in lst if r["enabled"]),
                "configured": waha.configured(), "profiles_sending": [p["name"] for p in trading.list_profiles() if p["whatsapp_on"]]}

    @app.post("/api/whatsapp/recipients/add")
    @api
    def wa_recipient_add():
        b = body()
        r = waha.add_recipient(b.get("value") or b.get("id"), b.get("label") or b.get("name") or "")
        db.log_event(0, "user", f"WhatsApp recipient added: {r['label'] or r['id'].split('@')[0]}")
        return _rec_view(r)

    @app.post("/api/whatsapp/recipients/toggle")
    @api
    def wa_recipient_toggle():
        b = body()
        r = waha.set_recipient_enabled(b.get("id"), bool(b.get("enabled")))
        db.log_event(0, "user", f"WhatsApp recipient {'switched on' if r['enabled'] else 'switched off'}: {r['label'] or r['id'].split('@')[0]}")
        return _rec_view(r)

    @app.post("/api/whatsapp/recipients/remove")
    @api
    def wa_recipient_remove():
        r = waha.remove_recipient(body().get("id"))
        db.log_event(0, "user", f"WhatsApp recipient removed: {r['label'] or r['id'].split('@')[0]}")
        return {"ok": True}

    @app.post("/api/whatsapp/recipients/test")
    @api
    def wa_recipient_test():
        waha.send_text("PSX Advisor: test message for this recipient.", only=body().get("id"))
        return {"sent": True}

    # ---------- NCCPL market information (VaR margins, FIPI / LIPI) ----------
    @app.get("/api/nccpl")
    @api
    def nccpl_status():
        return nccpl.status()

    @app.post("/api/nccpl/set")
    @api
    def nccpl_set():
        b = body()
        if "daily" in b:
            db.set_setting("nccpl_daily", bool(b["daily"]))
        if "inbox_dir" in b:
            nccpl.set_inbox_dir(str(b["inbox_dir"] or ""))
        if "scan_times" in b:
            nccpl.set_scan_times(str(b["scan_times"] or ""))
        if "latest_only" in b:
            db.set_setting("nccpl_latest_only", bool(b["latest_only"]))
        if "engine" in b or "mode" in b:
            e, m = nccpl.settings()
            nccpl.set_engine(b.get("engine", e), b.get("mode", m))
        return nccpl.status()

    @app.post("/api/nccpl/inbox/run")
    @api
    def nccpl_inbox_run():
        out = nccpl.scan_now("manual")          # the person pressed the button: read the folder now, even a file written a moment ago
        if not (out["read"] or out["failed"]):
            out["messages"].append("No XML file is waiting in the folder")
        return out

    # ---------- phone push notifications ----------
    @app.get("/api/push")
    @api
    def push_status():
        return push.status()

    @app.post("/api/push/set")
    @api
    def push_set():
        db.set_setting("push_enabled", bool(body().get("enabled")))
        return push.status()

    @app.post("/api/push/test")
    @api
    def push_test():
        pid = body().get("profile_id")
        return push.send_test(int(pid) if pid else None)

    @app.post("/api/push/remove")
    @api
    def push_remove():
        with db.tx() as c:
            c.execute("DELETE FROM push_devices WHERE id=?", (int(body().get("id")),))
        return push.status()

    @app.post("/api/nccpl/import")
    @api
    def nccpl_import():
        f = request.files.get("file")
        if f is None or not f.filename:
            raise ValueError("Choose the saved NCCPL page first")
        raw = f.read(30 * 1024 * 1024 + 1)
        if len(raw) > 30 * 1024 * 1024:
            raise ValueError("That file is too large to be the NCCPL page (limit 30 MB)")
        text = raw.decode("utf-8-sig", errors="replace")
        if f.filename.lower().endswith(".xml") or text.lstrip().startswith("<?xml"):
            rec = nccpl.import_xml(text, f.filename)
        else:
            rec = nccpl.import_page(text, f.filename)
        return {"ok": True, "message": rec["message"], "date": rec["date"], "new_date": rec["new_date"]}

    @app.post("/api/nccpl/fetch")
    @api
    def nccpl_fetch():
        if config.demo_mode():
            raise ValueError("Demo mode is on, so there is no network")
        pages = body().get("pages") or None
        if pages is not None and (not isinstance(pages, list) or any(p not in nccpl.PAGES for p in pages)):
            raise ValueError("Unknown NCCPL page")
        return nccpl.start_fetch(pages)

    # ---------- Score Lab (daily short-term score, test only) ----------
    @app.get("/api/dayscore")
    @api
    def dayscore_status():
        return dayscore.status(include_report=request.args.get("brief") != "1")

    @app.post("/api/dayscore/run")
    @api
    def dayscore_run():
        return dayscore.start(body())

    @app.get("/api/research/queue")
    @api
    def research_get():
        return dayscore.research_status()

    @app.post("/api/research/queue")
    @api
    def research_post():
        b = body()
        if b.get("clear"):
            return dayscore.research_clear()
        return dayscore.research_set(b.get("symbol"), bool(b.get("on", True)))

    @app.post("/api/research/queue/run")
    @api
    def research_run_all():
        return {**dayscore.research_start(), **dayscore.research_status()}

    @app.get("/api/dayscore/stock/<symbol>")
    @api
    def dayscore_stock(symbol):
        try:
            ms = float(request.args.get("min_score") or dayscore.DEFAULT_MIN_SCORE)
        except ValueError:
            raise ValueError("min_score must be a number")
        return dayscore.stock_detail(safe_symbol(symbol), ms)

    # ---------- Investing.com engine (built-in or Scrapling) ----------
    @app.get("/api/investing-engine")
    @api
    def inv_engine_status():
        return investing_engine.status()

    @app.post("/api/investing-engine/set")
    @api
    def inv_engine_set():
        b = body()
        return investing_engine.set_engine(b.get("engine"), b.get("mode") or "http")

    @app.post("/api/investing-engine/test")
    @api
    def inv_engine_test():
        b = body()
        return investing_engine.test(b.get("engine") or None, b.get("mode") or None)

    @app.post("/api/investing-engine/update")
    @api
    def inv_engine_update():
        syms = [x for x in re.split(r"[\s,;]+", str(body().get("symbols") or "")) if x]
        return investing_engine.start_update(syms or None)

    # ---------- settings & mapping ----------
    SECRET = {"waha_api_key", "gemini_api_key"}

    @app.get("/api/settings/export/<int:pid>")
    def settings_export(pid):
        try:
            data = backup.export_settings(pid)
        except (trading.OrderError, ValueError, KeyError) as e:
            return jsonify(error=str(e)), 400
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", data["profile"]["name"]).strip("_") or "profile"
        resp = jsonify(data)
        resp.headers["Content-Disposition"] = f'attachment; filename="psx-settings-{name}-{data["exported_at"][:10]}.json"'
        return resp

    @app.post("/api/settings/import/<int:pid>")
    @api
    def settings_import(pid):
        return backup.import_settings(pid, body().get("data"))

    @app.get("/api/settings")
    @api
    def get_settings():
        s = db.all_settings()
        for k in SECRET:
            s[k] = "********" if s.get(k) else ""
        s["fee_all_in_bps"] = charges.all_in_bps()          # shown to the trade ticket; not a stored setting
        return {"settings": s, "market_open": market.is_open(),
                "defaults": {"market_windows": config.DEFAULT_SETTINGS["market_windows"]}}

    @app.post("/api/settings")
    @api
    def set_settings():
        for k, v in body().items():
            if k in SECRET and v == "********":
                continue
            if k in ("waha_recipients", "waha_group_id", "waha_group_name"):
                continue                                  # managed through /api/whatsapp/recipients
            if k == "waha_number" and v:
                v = waha.normalize_number(v)
            if k == "waha_group_id" and v:
                v = waha.check_group_id(v)
            if k in ("digest_start_time", "digest_mid_time", "digest_end_time"):
                if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(v or "")):
                    raise ValueError("Time must look like 09:30 (24-hour, HH:MM)")
            if k == "gemini_model":
                v = gemini_trader.validate_model(v)
            if k == "gemini_schedule":
                v = ",".join(gemini_trader.parse_schedule(v))
            if k == "waha_url" and v and not re.match(r"^https?://", v):
                raise ValueError("WAHA URL must start with http:// or https://")
            if k in ("investing_engine", "investing_engine_mode", "nccpl_engine", "nccpl_mode", "nccpl_urls"):
                continue                                  # changed only through /api/investing-engine/set, which checks Scrapling is installed
            if k == "signal_source":
                if v not in signals.VALID_MODES:
                    raise ValueError("Signal source must be auto, psx, or investing")
            if k in ("cooldown_days", "loss_cooldown_days"):
                try:
                    ok = 0 <= int(v) <= 30 and float(v) == int(v)
                except (TypeError, ValueError):
                    ok = False
                if not ok:
                    raise ValueError("Cooldown must be a whole number of days from 0 to 30")
            if k in config.DEFAULT_SETTINGS:
                dv = config.DEFAULT_SETTINGS[k]
                if isinstance(dv, bool):
                    v = bool(v)
                elif isinstance(dv, (int, float)):
                    v = type(dv)(v)
                db.set_setting(k, v)
        return {"ok": True}

    @app.get("/api/status")
    @api
    def status():
        b = investing.blocked_until()
        show_inv = bool(db.get_setting("show_investing_warnings"))
        return {"universe": universe.status(), "last_quotes": db.get_kv("last_quotes_at"),
                "signal_source": signals.signal_source_mode(),
                "show_investing_warnings": show_inv,
                "investing_blocked_until": iso(b) if show_inv and b and investing.is_blocked() else None,
                "investing_block_reason": db.get_kv("investing_block_reason", "") if show_inv and investing.is_blocked() else "",
                "investing_last_ok": db.get_kv("investing_last_ok"), "market_open": market.is_open(),
                "demo": config.demo_mode(),
                "companies": db.row("SELECT COUNT(*) n FROM companies")["n"]}

    @app.get("/api/stocks/top")
    @api
    def stocks_top():
        pid = request.args.get("profile_id", type=int)
        if pid:
            trading.get_profile(pid)
        return topstocks.top(request.args.get("kind", "setups"), pid)

    @app.get("/api/stock/<symbol>")
    @api
    def stock_view(symbol):
        return stockview.view(safe_symbol(symbol), refresh=request.args.get("refresh") == "1")

    @app.get("/api/symbolmap")
    @api
    def symbolmap():
        q = (request.args.get("q") or "").strip().lower()
        flt = request.args.get("filter") or "all"
        maps = {m["symbol"]: m for m in db.rows("SELECT * FROM symbol_map")}
        cats = symbol_catalog.entries()
        held = {r["symbol"] for r in db.rows("SELECT DISTINCT symbol FROM holdings UNION SELECT DISTINCT symbol FROM watchlist")}
        out = []
        for c in db.rows("SELECT symbol,name,price_p,in_kse100,in_kse30,in_kmi30,in_psxdiv20 FROM companies ORDER BY symbol"):
            m = maps.get(c["symbol"])
            cat = cats.get(c["symbol"]) or {}
            row = {"symbol": c["symbol"], "name": c["name"], "price": pkr(c["price_p"]), "held": c["symbol"] in held,
                   "ticker": cat.get("ticker") or "", "in_catalog": bool(cat),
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
        symbol_catalog.forget(sym)
        return {"ok": True}

    @app.get("/api/symbolcatalog/export")
    def catalog_export():
        return Response(symbol_catalog.export_text(), mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=psx_investing_symbol_catalog.json"})

    @app.post("/api/symbolcatalog/import")
    @api
    def catalog_import():
        items = symbol_catalog.parse_import(body().get("text") or "")
        known = {r["symbol"] for r in db.rows("SELECT symbol FROM companies")}
        applied = 0
        for sym, v in items.items():
            symbol_catalog.remember(sym, v["slug"], ticker=v["ticker"], name=v["name"], source="manual")
            if sym in known:
                investing.set_mapping(sym, v["slug"], verified=0, manual=1, remember=False)
                applied += 1
        return {"ok": True, "entries": len(items), "applied": applied}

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
