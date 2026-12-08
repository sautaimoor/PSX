"""Tests for the Self-Learning Closed-Loop Auto-Buy Engine, Adaptive Exits,
Efficiency Dashboard API, and One-Click AI Diagnostic Tuning Log (.md) Export."""
import unittest
from datetime import timedelta

from tests.test_core import Base
from psx_app import auto_learner, db, horizon, pipeline, scanner, signals, topstocks, trading, util, web, xmlstore


class TestAutoLearner(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("SelfLearnPro", 5_000_000)

    def _set_company(self, sym, **cols):
        sets = ", ".join(f"{k}=?" for k in cols)
        with db.tx() as c:
            c.execute(f"UPDATE companies SET {sets} WHERE symbol=?", (*cols.values(), sym))

    def _set_signal(self, sym, verdict="BUY"):
        with db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO signals(symbol,source,ts,verdict,reliable) VALUES(?,?,?,?,1)",
                (sym, "demo", util.iso(), verdict),
            )

    def _seed_bars(self, sym, base=100.0, n=30, step=0.0, spread=2.0):
        d0 = util.now_pkt().date() - timedelta(days=n + 15)
        bars = []
        d = d0
        px = base
        while len(bars) < n:
            if d.weekday() < 5:
                px = max(5.0, px + step)
                bars.append({"d": d.isoformat(), "o": px, "h": px + spread, "l": max(1.0, px - spread), "c": px, "v": 500_000})
            d += timedelta(days=1)
        xmlstore.save_history(sym, bars, "test")

    def _seed_kse100_regime(self, direction="uptrend"):
        d0 = util.now_pkt().date() - timedelta(days=25)
        vals = [100_000.0 + i * 200.0 for i in range(20)] if direction == "uptrend" else [110_000.0 - i * 300.0 for i in range(20)]
        hist = [{"d": (d0 + timedelta(days=i)).isoformat(), "c": v} for i, v in enumerate(vals)]
        db.set_kv("macro_hist:KSE-100", hist)
        db.set_kv("macro:KSE-100", {"last": vals[-1], "change_pct": 0.4 if direction == "uptrend" else -1.1, "ts": util.iso()})

    # 1. Archetype classification, regime tagging & persistence on holdings/trades
    def test_archetype_classification_and_regime_tagging(self):
        self.assertEqual(
            auto_learner.classify_archetype("DEM01", comp={"in_kse30": 1}, hz={"horizon": "long", "fit": "full"}),
            "VALUE_KSE30",
        )
        self.assertEqual(
            auto_learner.classify_archetype("DEM01", comp={"change_pct": 1.8}, hz={"horizon": "short"}, rvol=2.3),
            "BREAKOUT_VOL",
        )
        self.assertEqual(
            auto_learner.classify_archetype("DEM01", comp={"change_pct": -0.5}, hz={"horizon": "short", "reasons": ["Pullback to 20-DMA"]}, sig={"ma_buy": 8, "ma_sell": 2}, rvol=1.1),
            "PULLBACK_UPTREND",
        )
        self.assertEqual(
            auto_learner.classify_archetype("DEM01", comp={"change_pct": 0.5}, hz={"horizon": "medium"}, rvol=1.1, flow={"inflow_5d": 25_000_000}),
            "NCCPL_ACCUMULATION",
        )
        self.assertEqual(auto_learner.regime_tag({"regime": "uptrend"}), "KSE100_BULL")
        self.assertEqual(auto_learner.regime_tag({"regime": "downtrend"}), "KSE100_BEAR")

        # Persisted on BUY holding and carried into SELL trade with hold_days & exit_kind
        self._set_company("DEM01", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(
            self.pid, "DEM01", "BUY", 100, "AUTOPILOT", "breakout entry",
            archetype="BREAKOUT_VOL", regime="KSE100_BULL",
        )
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        self.assertEqual(h["archetype"], "BREAKOUT_VOL")
        self.assertEqual(h["regime"], "KSE100_BULL")
        # Backdate holding opened by 7 calendar days (>= 4 trading days)
        old_ts = (util.now_pkt() - timedelta(days=7)).isoformat(timespec="seconds")
        with db.tx() as c:
            c.execute("UPDATE holdings SET opened=?, horizon='short' WHERE profile_id=? AND symbol='DEM01'", (old_ts, self.pid))
        self._set_company("DEM01", price_p=10_800, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM01", "SELL", 100, "AUTOPILOT", "Short-Term target reached (+8.0%)")
        tr = db.row("SELECT * FROM trades WHERE profile_id=? AND symbol='DEM01' AND side='SELL' ORDER BY id DESC LIMIT 1", (self.pid,))
        self.assertEqual(tr["archetype"], "BREAKOUT_VOL")
        self.assertEqual(tr["regime"], "KSE100_BULL")
        self.assertEqual(tr["horizon"], "short")
        self.assertEqual(tr["exit_kind"], "Target")
        self.assertGreaterEqual(int(tr["hold_days"]), 4)

    # 2. Closed-loop rolling 20-trade bandit weighting (Boosted / Active / Throttled)
    def test_closed_loop_bandit_weighting_and_multipliers(self):
        def _roundtrip(sym, arch, buy_p, sell_p, regime="KSE100_BULL"):
            self._set_company(sym, price_p=buy_p, change_pct=0.0, quote_updated=util.iso())
            trading.place_order(self.pid, sym, "BUY", 100, "AUTOPILOT", f"entry {arch}", archetype=arch, regime=regime)
            self._set_company(sym, price_p=sell_p, change_pct=0.0, quote_updated=util.iso())
            trading.place_order(self.pid, sym, "SELL", 100, "AUTOPILOT", f"exit {arch}")

        # BREAKOUT_VOL: 2 big wins (+12%, +10%), 1 small loss (-3%) => PF >> 1.5 => Boosted (1.5x)
        _roundtrip("DEM01", "BREAKOUT_VOL", 10_000, 11_200)
        _roundtrip("DEM01", "BREAKOUT_VOL", 10_000, 11_000)
        _roundtrip("DEM01", "BREAKOUT_VOL", 10_000, 9_700)

        # PULLBACK_UPTREND: 1 win (+6%), 1 loss (-4.5%) => PF ~1.22 => Active (1.0x)
        _roundtrip("DEM02", "PULLBACK_UPTREND", 10_000, 10_600)
        _roundtrip("DEM02", "PULLBACK_UPTREND", 10_000, 9_550)

        # NCCPL_ACCUMULATION: 1 small win (+2%), 2 losses (-5%, -4%) => PF < 1.1 => Throttled (0.25x)
        _roundtrip("DEM03", "NCCPL_ACCUMULATION", 10_000, 10_200)
        _roundtrip("DEM03", "NCCPL_ACCUMULATION", 10_000, 9_500)
        _roundtrip("DEM03", "NCCPL_ACCUMULATION", 10_000, 9_600)

        # VALUE_KSE30: 0 trades => Neutral Active (1.0x)
        self.assertEqual(auto_learner.size_multiplier(self.pid, "BREAKOUT_VOL"), 1.5)
        self.assertEqual(auto_learner.size_multiplier(self.pid, "PULLBACK_UPTREND"), 1.0)
        self.assertEqual(auto_learner.size_multiplier(self.pid, "NCCPL_ACCUMULATION"), 0.25)
        self.assertEqual(auto_learner.size_multiplier(self.pid, "VALUE_KSE30"), 1.0)

        dash = auto_learner.dashboard(self.pid)
        by_id = {x["id"]: x for x in dash["archetypes"]}
        self.assertEqual(by_id["BREAKOUT_VOL"]["status"], "Boosted")
        self.assertEqual(by_id["PULLBACK_UPTREND"]["status"], "Active")
        self.assertEqual(by_id["NCCPL_ACCUMULATION"]["status"], "Throttled")
        self.assertEqual(by_id["VALUE_KSE30"]["status"], "Active")
        self.assertAlmostEqual(sum(x["learned_weight_pct"] for x in dash["archetypes"]), 100.0, delta=0.5)
        self.assertGreater(by_id["BREAKOUT_VOL"]["learned_weight_pct"], by_id["PULLBACK_UPTREND"]["learned_weight_pct"])
        self.assertLess(by_id["NCCPL_ACCUMULATION"]["learned_weight_pct"], by_id["PULLBACK_UPTREND"]["learned_weight_pct"])

    # 3. Fee-Aware Expected Edge Gate
    def test_fee_aware_expected_edge_gate(self):
        # Standard PKR 100 stock (10_000 paisa) with +6% target (10_600 paisa): RT fees ~0.43%, net edge ~5.57% >= 2.0% -> PASS
        ok, d = auto_learner.expected_edge_check(10_000, 10_600)
        self.assertTrue(ok)
        self.assertGreater(d["net_edge_pct"], 5.0)
        self.assertGreater(d["round_trip_fee_pct"], 0.3)
        self.assertEqual(d["reason"], "")

        # Tight target +2.1% on PKR 100 stock: 2.1 - 0.43 = 1.67% < 2.0% -> BLOCKED
        ok2, d2 = auto_learner.expected_edge_check(10_000, 10_210)
        self.assertFalse(ok2)
        self.assertLess(d2["net_edge_pct"], 2.0)
        self.assertIn("Fee-Edge Gate", d2["reason"])

        # Low-priced penny stock (PKR 2.00 = 200 paisa) where broker min Rs 0.03/sh makes RT fee > 3% -> +4.5% target blocked!
        ok3, d3 = auto_learner.expected_edge_check(200, 209)
        self.assertFalse(ok3)
        self.assertGreater(d3["round_trip_fee_pct"], 3.0)
        self.assertLess(d3["net_edge_pct"], 2.0)

    # 4. Short-Term Time-Stop for Dead Money (>= 4 trading days, net P&L in [-1%, +1%])
    def test_short_term_time_stop_dead_money(self):
        self._seed_bars("DEM01", base=100.0, n=30, spread=1.5)
        self._seed_bars("DEM02", base=100.0, n=30, spread=1.5)
        self._set_company("DEM01", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        self._set_company("DEM02", price_p=10_000, change_pct=0.0, quote_updated=util.iso())

        trading.place_order(self.pid, "DEM01", "BUY", 100, "AUTOPILOT", "short swing", archetype="BREAKOUT_VOL", regime="KSE100_BULL")
        trading.place_order(self.pid, "DEM02", "BUY", 100, "AUTOPILOT", "short swing", archetype="BREAKOUT_VOL", regime="KSE100_BULL")
        old_ts = (util.now_pkt() - timedelta(days=8)).isoformat(timespec="seconds")   # >= 4 trading days
        fresh_ts = (util.now_pkt() - timedelta(days=1)).isoformat(timespec="seconds")  # < 4 trading days
        with db.tx() as c:
            c.execute("UPDATE holdings SET horizon='short', target_p=10600, stop_p=9500, peak_p=10050, opened=? WHERE profile_id=? AND symbol='DEM01'", (old_ts, self.pid))
            c.execute("UPDATE holdings SET horizon='short', target_p=10600, stop_p=9500, peak_p=10050, opened=? WHERE profile_id=? AND symbol='DEM02'", (fresh_ts, self.pid))

        # Keep both flat (+0.3% gross -> ~ -0.1% net, inside [-1%, +1%])
        self._set_company("DEM01", price_p=10_030, change_pct=0.3, quote_updated=util.iso())
        self._set_company("DEM02", price_p=10_030, change_pct=0.3, quote_updated=util.iso())
        self._set_signal("DEM01", "BUY")
        self._set_signal("DEM02", "BUY")

        p = trading.get_profile(self.pid)
        sold = []
        def sell(h_dict, reason, source="AUTOPILOT"):
            trading.place_order(self.pid, h_dict["symbol"], "SELL", h_dict["shares"], source, reason)
            sold.append((h_dict["symbol"], h_dict["shares"], reason))
        notes = []
        note = lambda msg, tone="info": notes.append((msg, tone))
        n = pipeline.exits(self.pid, p, True, sell, note)
        self.assertEqual(n, 1)
        sold_syms = [s[0] for s in sold]
        self.assertIn("DEM01", sold_syms)
        self.assertNotIn("DEM02", sold_syms)
        tr = db.row("SELECT * FROM trades WHERE profile_id=? AND symbol='DEM01' AND side='SELL' ORDER BY id DESC LIMIT 1", (self.pid,))
        self.assertEqual(tr["exit_kind"], "TimeStop")
        self.assertIn("Time-Stop", tr["reason"])

    # 5. Adaptive Breakeven (+3.0% -> Entry*1.005) + 1.5 * ATR(14) Trail
    def test_adaptive_breakeven_and_atr14_trail(self):
        # High-low spread of 4.0 around 100 => ATR(14) = 4.0 => 1.5 * ATR% = 6.0%
        self._seed_bars("DEM03", base=100.0, n=30, step=0.0, spread=2.0)
        self._set_company("DEM03", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM03", "BUY", 100, "AUTOPILOT", "medium entry", archetype="PULLBACK_UPTREND", regime="KSE100_BULL")
        with db.tx() as c:
            c.execute(
                "UPDATE holdings SET horizon='medium', target_p=11500, stop_p=9500, peak_p=10000, trail_pct=5.0, be_locked=0 WHERE profile_id=? AND symbol='DEM03'",
                (self.pid,),
            )
        self._set_signal("DEM03", "BUY")

        # Price rises +3.5% (hits +3.0% breakeven trigger, still below +15% target)
        p = trading.get_profile(self.pid)
        sold = []
        def sell(h_dict, reason, source="AUTOPILOT"):
            trading.place_order(self.pid, h_dict["symbol"], "SELL", h_dict["shares"], source, reason)
            sold.append((h_dict["symbol"], h_dict["shares"], reason))
        notes = []
        note = lambda msg, tone="info": notes.append((msg, tone))
        self._set_company("DEM03", price_p=10_350, change_pct=3.5, quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 0)
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM03'", (self.pid,))
        self.assertEqual(int(h["be_locked"]), 1)
        expected_be_p = round(10_000 * 1.005)
        self.assertGreaterEqual(int(h["stop_p"]), expected_be_p)
        expected_trail = auto_learner.atr_trail_pct("DEM03", fallback=5.0)
        self.assertAlmostEqual(expected_trail, 6.0, places=1)
        self.assertAlmostEqual(float(h["trail_pct"]), expected_trail, places=2)
        self.assertEqual(int(h["peak_p"]), 10_350)

        # Now price rallies to 112.00 (+12%), peak updates, then pulls back > trail_pct below peak -> trailing exit!
        self._set_company("DEM03", price_p=11_200, change_pct=2.0, quote_updated=util.iso())
        horizon.track_peaks()
        drop_px = round(112.0 * (1.0 - (expected_trail + 1.0) / 100.0) * 100)
        self._set_company("DEM03", price_p=drop_px, change_pct=-3.0, quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertEqual(len(sold), 1)
        self.assertEqual(sold[0][0], "DEM03")
        tr = db.row("SELECT * FROM trades WHERE profile_id=? AND symbol='DEM03' AND side='SELL' ORDER BY id DESC LIMIT 1", (self.pid,))
        self.assertEqual(tr["exit_kind"], "Trail")

    # 6. Efficiency Dashboard API, One-Click AI Tuning Log (.md) Export, and UI rendering
    def test_dashboard_api_tuning_log_export_and_ui(self):
        self._seed_kse100_regime("uptrend")
        # Create 2 closed trades (1 win held >= 4d, 1 loss held <= 2d)
        self._set_company("DEM01", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM01", "BUY", 100, "AUTOPILOT", "buy", archetype="BREAKOUT_VOL", regime="KSE100_BULL")
        with db.tx() as c:
            c.execute("UPDATE holdings SET horizon='short', opened=? WHERE profile_id=? AND symbol='DEM01'",
                      ((util.now_pkt() - timedelta(days=9)).isoformat(timespec="seconds"), self.pid))
        self._set_company("DEM01", price_p=10_900, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM01", "SELL", 100, "AUTOPILOT", "Short-Term target reached (+9.0%)")

        self._set_company("DEM02", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM02", "BUY", 100, "AUTOPILOT", "buy", archetype="PULLBACK_UPTREND", regime="KSE100_BULL")
        with db.tx() as c:
            c.execute("UPDATE holdings SET horizon='short', opened=? WHERE profile_id=? AND symbol='DEM02'",
                      ((util.now_pkt() - timedelta(days=1)).isoformat(timespec="seconds"), self.pid))
        self._set_company("DEM02", price_p=9_650, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM02", "SELL", 100, "AUTOPILOT", "Short-Term stop-loss hit (-3.5%)")

        # Record rejected candidates
        auto_learner.record_rejections(self.pid, [
            {"symbol": "DEM03", "name": "Demo Three", "score": 76.5, "alpha": 78.2, "verdict": "BUY", "horizon": "short", "archetype": "BREAKOUT_VOL", "result": "Fee-Edge Gate: net edge +1.40% < 2.0%"},
            {"symbol": "DEM04", "name": "Demo Four", "score": 71.0, "alpha": 70.1, "verdict": "NEUTRAL", "horizon": "medium", "archetype": "PULLBACK_UPTREND", "result": "verdict NEUTRAL"},
        ])

        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})

        # Efficiency Dashboard API
        r = c.get(f"/api/learner/{self.pid}")
        self.assertEqual(r.status_code, 200, r.get_json())
        j = r.get_json()
        self.assertEqual(j["kpis"]["closed_trades"], 2)
        self.assertEqual(j["kpis"]["wins"], 1)
        self.assertEqual(j["kpis"]["losses"], 1)
        self.assertEqual(j["kpis"]["win_rate_pct"], 50.0)
        self.assertGreater(j["kpis"]["net_pnl_after_fees"], 0)
        self.assertGreater(j["kpis"]["profit_factor"], 1.5)
        self.assertGreater(j["kpis"]["avg_hold_winners"], j["kpis"]["avg_hold_losers"])
        self.assertEqual(len(j["archetypes"]), 4)

        # One-Click AI Tuning Log (.md) Export
        rmd = c.get(f"/api/learner/{self.pid}/tuning-log.md")
        self.assertEqual(rmd.status_code, 200)
        self.assertIn("text/markdown", rmd.content_type)
        self.assertIn("attachment; filename=", rmd.headers.get("Content-Disposition", ""))
        self.assertIn(".md", rmd.headers.get("Content-Disposition", ""))
        md = rmd.get_data(as_text=True)
        for must_have in (
            "## 1. Current Auto-Buy, Horizon & Risk Settings",
            "## 2. Strategy Archetype Self-Learning Performance",
            "## 3. Last 30 Closed Trades",
            "## 4. Top 10 Rejected Candidates",
            "BREAKOUT_VOL",
            "PULLBACK_UPTREND",
            "DEM01",
            "DEM02",
            "DEM03",
            "Fee-Edge Gate",
            "Target",
            "Stop",
        ):
            self.assertIn(must_have, md, f"Missing {must_have!r} in tuning log markdown")

        # Main UI HTML contains the new Efficiency View & Export button
        html = c.get("/").get_data(as_text=True)
        for token in (
            'id="effKpiStrip"',
            'id="learnerPanel"',
            'id="btnTuningLog"',
            "Export AI Tuning Log (.md)",
            "/api/learner/",
            'id="wkPerfCanvas"',
        ):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main()
