"""Tests for the Gemini AI Autonomous Portfolio Manager (6x/day schedule + hard Python guardrails)
and the External AI Decision API (/api/m/v1/profiles/<pid>/ai/snapshot & /ai/decisions)."""
import unittest
from datetime import datetime, timedelta

from tests.test_core import Base
from psx_app import config, db, gemini_trader, horizon, mobile, scanner, trading, util, web, xmlstore


class TestGeminiTrader(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("GeminiPro", 1_000_000)
        # Ensure DEM01 & DEM02 (Cement) and DEM03 (Fertilizer) have fresh prices & liquid history
        self._set_company("DEM01", sector="CEMENT", tier="SAFE", shariah="Islamic", price_p=10_000, volume=300_000, change_pct=1.0)
        self._set_company("DEM02", sector="CEMENT", tier="SAFE", shariah="Islamic", price_p=10_000, volume=300_000, change_pct=1.0)
        self._set_company("DEM03", sector="FERTILIZER", tier="SAFE", shariah="Islamic", price_p=10_000, volume=300_000, change_pct=1.0)
        self._set_company("DEM04", sector="SUGAR", tier="HIGH", shariah="Conventional", price_p=10_000, volume=5_000, change_pct=1.0)
        for sym, vol in (("DEM01", 300_000), ("DEM02", 300_000), ("DEM03", 300_000), ("DEM04", 5_000)):
            self._seed_bars(sym, base=100.0, vol=vol)

    def _set_company(self, sym, **cols):
        sets = ", ".join(f"{k}=?" for k in cols)
        with db.tx() as c:
            c.execute(f"UPDATE companies SET {sets}, quote_updated=? WHERE symbol=?", (*cols.values(), util.iso(), sym))

    def _seed_bars(self, sym, base=100.0, vol=300_000, n=30):
        d0 = util.now_pkt().date() - timedelta(days=n + 15)
        bars, d = [], d0
        while len(bars) < n:
            if d.weekday() < 5:
                bars.append({"d": d.isoformat(), "o": base, "h": base + 1.5, "l": base - 1.5, "c": base, "v": vol})
            d += timedelta(days=1)
        xmlstore.save_history(sym, bars, "test")

    def at(self, hh, mm, day=1):        # 2026-12-01 is Tuesday
        return datetime(2026, 12, day, hh, mm, tzinfo=config.TZ)

    # 1. Config, budget split, schedule validation, and API key masking
    def test_config_budget_split_and_secret_masking(self):
        scanner.set_cfg(self.pid, {"on": True, "budget": 600_000})
        # Budget exceeding remaining equity is rejected
        with self.assertRaises(trading.OrderError):
            gemini_trader.set_cfg(self.pid, {"on": True, "budget": 500_000})
        # Budget fitting inside equity succeeds
        cfg = gemini_trader.set_cfg(self.pid, {
            "on": True, "budget": 400_000, "max_positions": 4, "api_key": "AIza-secret-test-key",
            "model": "gemini-2.5-flash", "schedule": "09:30,10:30,11:30,12:30,14:00,15:15",
        })
        self.assertTrue(cfg["on"])
        self.assertEqual(cfg["budget"], 400_000)
        self.assertTrue(gemini_trader.configured())
        self.assertEqual(len(gemini_trader.scheduled_slots()), 6)

        # Invalid schedule rejected
        with self.assertRaises(ValueError):
            gemini_trader.parse_schedule("09:30,25:99")

        # Web /api/settings masks gemini_api_key
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        st = c.get("/api/settings").get_json()["settings"]
        self.assertEqual(st["gemini_api_key"], "********")

    # 2. Snapshot builder
    def test_snapshot_builder_returns_complete_context(self):
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 400_000})
        snap = gemini_trader.build_snapshot(self.pid)
        for k in ("generated_at", "profile", "market_regime", "nccpl_5d_sectors", "self_learning", "gemini_holdings", "other_holdings", "candidates", "rules"):
            self.assertIn(k, snap)
        self.assertEqual(snap["profile"]["gemini_budget"], 400_000)
        self.assertGreater(len(snap["candidates"]), 0)

    # 3. Deterministic guardrails on apply_decisions (confidence, turnover, sector cap, ownership)
    def test_apply_decisions_enforces_guardrails_and_executes_buy_sell(self):
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 400_000, "max_positions": 4, "max_per_sector": 1, "min_turnover": 15_000_000, "min_confidence": 70})
        # Auto-buy owns DEM03 — Gemini must NOT be allowed to sell Auto-buy's stock
        trading.place_order(self.pid, "DEM03", "BUY", 100, "AUTOPILOT", "auto buy")

        decision = {
            "market_stance": "bullish",
            "summary": "Buying liquid Cement leader DEM01; skipping weak setups.",
            "decisions": [
                {"action": "BUY", "symbol": "DEM01", "allocation_pct": 25, "horizon": "medium", "confidence": 85, "reason": "Liquid KSE-30 Cement leader"},
                {"action": "BUY", "symbol": "DEM02", "allocation_pct": 25, "horizon": "medium", "confidence": 80, "reason": "Second Cement stock (should hit sector cap)"},
                {"action": "BUY", "symbol": "DEM04", "allocation_pct": 20, "horizon": "short", "confidence": 82, "reason": "Thin sugar stock (should fail turnover guardrail)"},
                {"action": "BUY", "symbol": "DEM05", "allocation_pct": 20, "horizon": "short", "confidence": 50, "reason": "Low confidence (should be skipped)"},
                {"action": "SELL", "symbol": "DEM03", "confidence": 90, "reason": "Should be blocked because Auto-buy owns DEM03"},
            ],
        }
        res = gemini_trader.apply_decisions(self.pid, decision, actor="GEMINI")
        self.assertEqual([b["symbol"] for b in res["bought"]], ["DEM01"])
        self.assertEqual(res["sold"], [])
        skip_map = {(s["action"], s["symbol"]): s["reason"] for s in res["skipped"]}
        self.assertIn("sector", skip_map[("BUY", "DEM02")].lower())
        self.assertIn("turnover", skip_map[("BUY", "DEM04")].lower())
        self.assertIn("confidence", skip_map[("BUY", "DEM05")].lower())
        self.assertIn("owned by auto", skip_map[("SELL", "DEM03")].lower())

        # Verify ownership == 'gemini' and horizon plan saved automatically
        self.assertEqual(trading.owners(self.pid).get("DEM01"), "gemini")
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        self.assertEqual(h["horizon"], "medium")
        self.assertGreater(h["target_p"], 10_000)

        # Now Gemini SELLs its own DEM01 after +8% gain
        self._set_company("DEM01", price_p=10_800)
        res2 = gemini_trader.apply_decisions(self.pid, {
            "market_stance": "neutral",
            "summary": "Taking +8% profit on DEM01",
            "decisions": [{"action": "SELL", "symbol": "DEM01", "confidence": 82, "reason": "Take profit"}],
        }, actor="GEMINI")
        self.assertEqual([s["symbol"] for s in res2["sold"]], ["DEM01"])
        self.assertGreater(res2["sold"][0]["realized"], 0)
        self.assertIsNone(db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,)))

    # 4. 6x/day trading-day scheduler (idempotent per slot, skips weekends)
    def test_six_times_daily_scheduler_runs_once_per_slot(self):
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 400_000, "api_key": "AIza-test", "schedule": "09:30,10:30,11:30,12:30,14:00,15:15"})
        trading.update_profile(self.pid, {"market_hours_only": 0})
        calls = []
        orig = gemini_trader.call_gemini
        gemini_trader.call_gemini = lambda snap, **kw: (calls.append(snap["profile"]["id"]), {"market_stance": "neutral", "summary": "Holding cash", "decisions": []})[1]
        self.addCleanup(setattr, gemini_trader, "call_gemini", orig)

        # Before 09:30 -> does nothing
        self.assertEqual(gemini_trader.maybe_run(self.at(9, 25)), [])
        # At 09:30 -> runs once
        self.assertEqual(gemini_trader.maybe_run(self.at(9, 30)), [(self.pid, "09:30")])
        # Duplicate tick at 09:35 inside same slot -> does NOT re-run
        self.assertEqual(gemini_trader.maybe_run(self.at(9, 35)), [])
        # At 12:30 -> runs slot 4
        self.assertEqual(gemini_trader.maybe_run(self.at(12, 30)), [(self.pid, "12:30")])
        # Saturday -> skipped
        self.assertEqual(gemini_trader.maybe_run(self.at(9, 30, day=5)), [])
        self.assertEqual(len(calls), 2)

    # 5. External AI Decision API (/api/m/v1/profiles/<pid>/ai/snapshot & /ai/decisions) + UI
    def test_external_ai_decision_api_and_ui(self):
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 400_000, "min_turnover": 15_000_000, "min_confidence": 65})
        read_tok = mobile.create_token("Reader", "read")["token"]
        trade_tok = mobile.create_token("AIAgent", "trade")["token"]

        app = web.create_app()
        c = app.test_client()

        # Snapshot works with read token
        r_snap = c.get(f"/api/m/v1/profiles/{self.pid}/ai/snapshot", headers={"Authorization": f"Bearer {read_tok}"})
        self.assertEqual(r_snap.status_code, 200)
        self.assertEqual(r_snap.get_json()["profile"]["id"], self.pid)

        # Decisions endpoint rejects read-only token (403)
        r_deny = c.post(
            f"/api/m/v1/profiles/{self.pid}/ai/decisions",
            json={"market_stance": "bullish", "summary": "test", "decisions": []},
            headers={"Authorization": f"Bearer {read_tok}"},
        )
        self.assertEqual(r_deny.status_code, 403)

        # Decisions endpoint executes valid BUY with trade token
        r_ok = c.post(
            f"/api/m/v1/profiles/{self.pid}/ai/decisions",
            json={
                "market_stance": "bullish",
                "summary": "External AI entering DEM01",
                "decisions": [{"action": "BUY", "symbol": "DEM01", "allocation_pct": 25, "horizon": "medium", "confidence": 80, "reason": "Strong breakout"}],
            },
            headers={"Authorization": f"Bearer {trade_tok}"},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.get_json())
        self.assertEqual([b["symbol"] for b in r_ok.get_json()["bought"]], ["DEM01"])

        # Dashboard UI & /api/gemini/<pid>
        c.post("/login", data={"password": "secret123"})
        g_st = c.get(f"/api/gemini/{self.pid}").get_json()
        self.assertEqual(g_st["positions"], 1)
        html = c.get("/").get_data(as_text=True)
        for tok in ('id="geminiPanel"', 'id="btnGmSave"', 'id="btnGmRun"', 'id="btnGmSnap"', 'id="btnGmModels"', "gemini-3.5-flash-lite", "deleteP(", "/api/gemini/"):
            self.assertIn(tok, html)

    # 6. Profile deletion cleans up all per-profile tables and kv keys safely
    def test_delete_profile_cleans_all_tables_and_kv(self):
        other = trading.create_profile("KeepMe", 500_000)
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "buy")
        scanner.set_cfg(self.pid, {"budget": 200_000})
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 300_000})
        trading.place_order(other, "DEM03", "BUY", 50, "MANUAL", "keep")

        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as sess:
            h = {"X-CSRF": sess["csrf"]}
        r = c.post(f"/api/profiles/{self.pid}/delete", json={}, headers=h)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["deleted"])

        self.assertIsNone(db.row("SELECT 1 FROM profiles WHERE id=?", (self.pid,)))
        self.assertEqual(db.rows("SELECT 1 FROM holdings WHERE profile_id=?", (self.pid,)), [])
        self.assertEqual(db.rows("SELECT 1 FROM trades WHERE profile_id=?", (self.pid,)), [])
        self.assertEqual(db.rows("SELECT 1 FROM ledger WHERE profile_id=?", (self.pid,)), [])
        self.assertIsNone(db.get_kv(f"gemini:{self.pid}", None))
        # Other profile untouched
        self.assertIsNotNone(db.row("SELECT 1 FROM profiles WHERE id=?", (other,)))
        self.assertEqual(len(db.rows("SELECT 1 FROM holdings WHERE profile_id=?", (other,))), 1)

    # 7. Automatic HTTP 404 fallback to Google's recommended replacement model
    def test_gemini_404_auto_fallback_updates_model(self):
        import json as _json
        db.set_setting("gemini_api_key", "AIza-test-key")
        db.set_setting("gemini_model", "gemini-2.5-flash")
        urls_called = []

        class _Resp:
            def __init__(self, code, data):
                self.status_code = code
                self._data = data
                self.text = _json.dumps(data)

            def json(self):
                return self._data

        def fake_post(url, **kw):
            urls_called.append(url)
            if "gemini-2.5-flash" in url:
                return _Resp(404, {"error": {"message": "This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.5-flash-lite for the latest features and improvements."}})
            return _Resp(200, {"candidates": [{"content": {"parts": [{"text": _json.dumps({"market_stance": "bullish", "summary": "Fallback worked", "decisions": []})}]}}]})

        orig_post = gemini_trader.requests.post
        gemini_trader.requests.post = fake_post
        self.addCleanup(setattr, gemini_trader.requests, "post", orig_post)

        snap = gemini_trader.build_snapshot(self.pid)
        out = gemini_trader.call_gemini(snap)
        self.assertEqual(out["_model"], "gemini-3.5-flash-lite")
        self.assertEqual(out["summary"], "Fallback worked")
        self.assertEqual(len(urls_called), 2)
        self.assertIn("gemini-3.5-flash-lite", urls_called[1])
        self.assertEqual(db.get_setting("gemini_model"), "gemini-3.5-flash-lite")

    # 8. Activity journal records BUY / SELL / HOLD / SKIPPED with full circumstances & filters
    def test_activity_journal_records_circumstances_and_filters(self):
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 400_000, "min_turnover": 15_000_000, "min_confidence": 70, "max_per_sector": 1})
        snap = gemini_trader.build_snapshot(self.pid)
        gemini_trader.apply_decisions(self.pid, {
            "market_stance": "bullish",
            "summary": "Buying DEM01, skipping DEM04 due to thin turnover",
            "decisions": [
                {"action": "BUY", "symbol": "DEM01", "allocation_pct": 25, "horizon": "medium", "confidence": 86, "reason": "Strong breakout + liquid KSE-30"},
                {"action": "BUY", "symbol": "DEM04", "allocation_pct": 20, "horizon": "short", "confidence": 80, "reason": "Speculative sugar pick"},
            ],
        }, actor="GEMINI", snapshot=snap, slot="09:30")

        # Second run: HOLD DEM01
        snap2 = gemini_trader.build_snapshot(self.pid)
        gemini_trader.apply_decisions(self.pid, {
            "market_stance": "bullish",
            "summary": "Holding DEM01 as trend remains intact",
            "decisions": [{"action": "HOLD", "symbol": "DEM01", "confidence": 84, "reason": "Trend intact above 20-DMA"}],
        }, actor="GEMINI", snapshot=snap2, slot="10:30")

        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})

        all_act = c.get(f"/api/gemini/{self.pid}/activity?action=all").get_json()
        self.assertEqual(len(all_act["runs"]), 2)
        tags = [d["tag"] for d in all_act["decisions"]]
        self.assertIn("BUY", tags)
        self.assertIn("HOLD", tags)
        self.assertIn("SKIPPED", tags)
        buy_entry = next(d for d in all_act["decisions"] if d["tag"] == "BUY")
        self.assertEqual(buy_entry["symbol"], "DEM01")
        self.assertEqual(buy_entry["circumstances"]["sector"], "Cement")
        self.assertIn("net_edge_pct", buy_entry["circumstances"])

        only_hold = c.get(f"/api/gemini/{self.pid}/activity?action=HOLD").get_json()
        self.assertTrue(all(d["tag"] == "HOLD" for d in only_hold["decisions"]))

        # Verify UI contains both Self-Learning Memory & Activity Journal containers
        html = c.get("/").get_data(as_text=True)
        for tok in ('id="gmLearnBox"', 'id="gmActBox"', 'id="btnGmReflect"', 'id="gmActTable"', 'id="gmLessons"', "/activity"):
            self.assertIn(tok, html)

    # 9. Closed-loop self-learning memory, playbook synthesis, AI reflection, and next-run prompt injection
    def test_closed_loop_self_learning_playbook_reflection_and_prompt_injection(self):
        import json as _json
        gemini_trader.set_cfg(self.pid, {"on": True, "budget": 500_000, "min_turnover": 15_000_000, "min_confidence": 65, "max_per_sector": 2})
        db.set_setting("cooldown_days", 0)
        db.set_setting("loss_cooldown_days", 0)

        def _cycle(sym, buy_px, sell_px, conf, rsi, reason):
            self._set_company(sym, price_p=buy_px)
            with db.tx() as c:
                c.execute("DELETE FROM cooldowns WHERE profile_id=?", (self.pid,))
                c.execute("INSERT OR REPLACE INTO signals(symbol,source,ts,verdict,rsi,reliable) VALUES(?,'demo',?,'STRONG BUY',?,1)", (sym, util.iso(), rsi))
            snap = gemini_trader.build_snapshot(self.pid)
            gemini_trader.apply_decisions(self.pid, {
                "market_stance": "bullish", "summary": f"Enter {sym}",
                "decisions": [{"action": "BUY", "symbol": sym, "allocation_pct": 20, "horizon": "short", "confidence": conf, "reason": reason}],
            }, actor="GEMINI", snapshot=snap)
            self._set_company(sym, price_p=sell_px)
            gemini_trader.apply_decisions(self.pid, {
                "market_stance": "neutral", "summary": f"Exit {sym}",
                "decisions": [{"action": "SELL", "symbol": sym, "confidence": 85, "reason": "Close position"}],
            }, actor="GEMINI")

        # 2 winning Cement trades at high confidence (86%) & healthy RSI (52)
        _cycle("DEM01", 10_000, 10_800, 86, 52.0, "Cement breakout")
        _cycle("DEM02", 10_000, 10_700, 85, 54.0, "Cement follow-through")
        # 2 losing Fertilizer trades at medium confidence (70%) & overbought RSI (68)
        _cycle("DEM03", 10_000, 9_550, 70, 68.0, "Chased Fertilizer high RSI")
        _cycle("DEM03", 10_000, 9_600, 72, 67.0, "Chased Fertilizer again")

        mem = gemini_trader.rebuild_memory(self.pid)
        self.assertEqual(mem["kpis"]["trades"], 4)
        self.assertEqual(mem["kpis"]["wins"], 2)
        self.assertEqual(mem["kpis"]["losses"], 2)
        self.assertEqual(mem["kpis"]["win_rate"], 50.0)
        rule_texts = " | ".join(r["rule"] for r in mem["playbook_rules"])
        self.assertIn("Cement", rule_texts)
        self.assertIn("Fertilizer", rule_texts)
        self.assertIn("80%", rule_texts)
        self.assertIn("RSI >= 64", rule_texts)

        # Prompt injection: build_snapshot embeds gemini_memory for the next Gemini run!
        next_snap = gemini_trader.build_snapshot(self.pid)
        self.assertIn("gemini_memory", next_snap)
        self.assertEqual(len(next_snap["gemini_memory"]["recent_outcomes"]), 4)
        self.assertGreater(len(next_snap["gemini_memory"]["playbook_rules"]), 0)

        # AI self-reflection endpoint (/api/gemini/<pid>/reflect)
        db.set_setting("gemini_api_key", "AIza-reflect-test")
        class _Resp:
            status_code = 200
            text = ""
            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": _json.dumps({
                    "lessons": ["DO: Require >= 80% confidence on Cement breakouts", "AVOID: Buying stocks with RSI >= 64"],
                    "summary": "Updated playbook",
                })}]}}]}
        orig_post = gemini_trader.requests.post
        gemini_trader.requests.post = lambda *a, **kw: _Resp()
        self.addCleanup(setattr, gemini_trader.requests, "post", orig_post)

        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as sess:
            h = {"X-CSRF": sess["csrf"]}
        rf = c.post(f"/api/gemini/{self.pid}/reflect", json={}, headers=h)
        self.assertEqual(rf.status_code, 200, rf.get_json())
        lessons = rf.get_json()["memory"]["ai_lessons"]
        self.assertEqual(len(lessons), 2)
        self.assertIn("RSI >= 64", lessons[1])
        # Lessons now appear inside next snapshot's gemini_memory!
        self.assertEqual(gemini_trader.build_snapshot(self.pid)["gemini_memory"]["ai_lessons"], lessons)


if __name__ == "__main__":
    unittest.main()
