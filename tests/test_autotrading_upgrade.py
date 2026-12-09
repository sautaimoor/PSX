"""Tests for the upgraded Auto-Trading & Horizons module:
- 4-tier Aggressiveness Modes + Advanced Parameters manual override + JSON Export/Import
- Weekly Performance Bar Chart API (8-12 weeks, Invested / Holdings Value / Realized Profit / Realized Loss + Summary Strip)
- Composite Alpha Score + True Cross-Sector Diversification + Turbo Alpha RelVol >= 2.0x priority
- KSE-100 Market Regime Scaling (0.5x + positive NCCPL flow in Downtrend; 1.0x in Uptrend)
- Pyramiding (50% initial entry -> +50% add-on at +2.5% gain -> stop-loss raised to entry breakeven)
- Two-Stage Asymmetric Exit (Stage 1: 50% partial take-profit + breakeven stop + dynamic trail; Stage 2: trail / STRONG SELL / sharp negative NCCPL flow)
"""
import unittest
from datetime import timedelta

from tests.test_core import Base
from psx_app import autopilot, backup, db, horizon, nccpl, performance, pipeline, scanner, signals, tiers, topstocks, trading, util, web


class TestAutoTradingUpgrade(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("AlphaPro", 5_000_000)

    def _set_company(self, sym, **cols):
        sets = ", ".join(f"{k}=?" for k in cols)
        with db.tx() as c:
            c.execute(f"UPDATE companies SET {sets} WHERE symbol=?", (*cols.values(), sym))

    def _seed_kse100_regime(self, direction="uptrend"):
        """Write 20 daily closes for KSE-100 into kv so market_regime() reads deterministic index data."""
        d0 = util.now_pkt().date() - timedelta(days=25)
        if direction == "uptrend":
            vals = [100_000.0 + i * 200.0 for i in range(20)]          # latest 103,800 > SMA20 101,900
        else:
            vals = [110_000.0 - i * 300.0 for i in range(20)]          # latest 104,300 < SMA20 107,150
        hist = [{"d": (d0 + timedelta(days=i)).isoformat(), "c": v} for i, v in enumerate(vals)]
        db.set_kv("macro_hist:KSE-100", hist)
        db.set_kv("macro:KSE-100", {"last": vals[-1], "change_pct": 0.5 if direction == "uptrend" else -1.2, "ts": util.iso()})

    def _seed_nccpl_sector(self, sec_code, sector_name, inst_net, date_str=None):
        ds = date_str or util.now_pkt().date().isoformat()
        with db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,date_guess) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ds, "lipi_sector", "MUTUAL FUNDS", sec_code, sector_name, "REG", 1000, max(inst_net, 0), 1000, max(-inst_net, 0), 0, inst_net, 0, 0),
            )
        horizon.clear_cache()

    # 1. Aggressiveness modes & JSON backup round-trip
    def test_aggressiveness_modes_presets_and_backup_roundtrip(self):
        expected = {
            "conservative": ((60.0, 30.0, 10.0), 0.5, 78.0, 1, False, False),
            "balanced": ((45.0, 35.0, 20.0), 1.0, 72.0, 1, False, False),
            "aggressive": ((25.0, 40.0, 35.0), 1.5, 68.0, 2, True, False),
            "turbo": ((15.0, 35.0, 50.0), 2.0, 65.0, 2, True, True),
        }
        for mode, (split, risk_pct, min_sc, max_sec, pyr, rvol_p) in expected.items():
            cfg = scanner.set_cfg(self.pid, {"aggressiveness_mode": mode, "apply_mode": True})
            self.assertEqual((cfg["tier_low_pct"], cfg["tier_mid_pct"], cfg["tier_high_pct"]), split, mode)
            self.assertEqual((cfg["tier_risk_low"], cfg["tier_risk_mid"], cfg["tier_risk_high"]), (risk_pct, risk_pct, risk_pct), mode)
            self.assertEqual(cfg["min_score"], min_sc, mode)
            self.assertEqual(cfg["max_per_sector"], max_sec, mode)
            self.assertEqual(cfg["pyramiding"], pyr, mode)
            self.assertEqual(cfg["relvol_priority"], rvol_p, mode)
            self.assertEqual(tiers.aggressiveness_of(cfg), mode)
            self.assertEqual(scanner.state(self.pid)["aggressiveness"]["mode"], mode)

        # Manual override flips detected mode to custom
        cfg = scanner.set_cfg(self.pid, {"min_score": 71.0, "hz_short_trail": 3.0, "hz_short_partial": False})
        self.assertEqual(tiers.aggressiveness_of(cfg), "custom")

        # Export & import round-trip preserves all new parameters without altering switches
        scanner.set_cfg(self.pid, {"aggressiveness_mode": "aggressive", "apply_mode": True, "budget": 600_000, "on": True,
                                   "hz_short_trail": 3.5, "hz_medium_partial": False})
        snap = backup.export_settings(self.pid)
        scanner.set_cfg(self.pid, {"aggressiveness_mode": "conservative", "apply_mode": True, "budget": 100_000, "on": False,
                                   "hz_short_trail": 2.5, "hz_medium_partial": True})
        res = backup.import_settings(self.pid, snap)
        self.assertEqual(res["errors"], {})
        restored = scanner.get_cfg(self.pid)
        self.assertEqual(restored["aggressiveness_mode"], "aggressive")
        self.assertEqual(restored["pyramiding"], True)
        self.assertEqual(restored["hz_short_trail"], 3.5)
        self.assertEqual(restored["hz_medium_partial"], False)
        self.assertEqual(restored["on"], False)  # switch untouched

    # 2. Weekly performance bar chart API & summary strip
    def test_weekly_performance_chart_api_and_summary_metrics(self):
        self._set_company("DEM01", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        self._set_company("DEM02", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        # Winning closed trade (+10%)
        trading.place_order(self.pid, "DEM01", "BUY", 100, "AUTOPILOT", "buy win")
        self._set_company("DEM01", price_p=11_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM01", "SELL", 100, "AUTOPILOT", "sell win")
        # Losing closed trade (-5%)
        trading.place_order(self.pid, "DEM02", "BUY", 100, "AUTOPILOT", "buy loss")
        self._set_company("DEM02", price_p=9_500, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM02", "SELL", 100, "AUTOPILOT", "sell loss")
        # Open holding for current week invested vs holdings value
        self._set_company("DEM03", price_p=20_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM03", "BUY", 50, "AUTOPILOT", "open pos")
        self._set_company("DEM03", price_p=21_000, change_pct=0.0, quote_updated=util.iso())

        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        r = c.get(f"/api/performance/{self.pid}/weekly?weeks=10")
        self.assertEqual(r.status_code, 200, r.get_json())
        j = r.get_json()
        self.assertEqual(j["weeks"], 10)
        self.assertEqual(len(j["series"]), 10)
        cur = j["series"][-1]
        self.assertGreater(cur["invested"], 0)
        self.assertGreater(cur["holdings_value"], cur["invested"])
        self.assertGreater(cur["realized_profit"], 0)
        self.assertGreater(cur["realized_loss"], 0)
        sm = j["summary"]
        self.assertEqual(sm["wins"], 1)
        self.assertEqual(sm["losses"], 1)
        self.assertAlmostEqual(sm["win_rate_pct"], 50.0, places=1)
        self.assertGreater(sm["profit_factor"], 1.5)  # +10% win vs -5% loss -> PF ~ 1.8-2.0 after PSX fees

    # 3. Composite Alpha Score + True Cross-Sector Diversification + Turbo Alpha RelVol priority
    def test_true_sector_diversification_and_composite_alpha_and_turbo_relvol(self):
        self._seed_kse100_regime("uptrend")
        # Set up 3 strong stocks: DEM01 & DEM02 in Cement (0804), DEM03 in Fertilizer (0807)
        self._set_company("DEM01", tier="SAFE", sector="CEMENT", price_p=10_000, volume=1_000_000, change_pct=1.0)
        self._set_company("DEM02", tier="SAFE", sector="CEMENT", price_p=10_000, volume=1_000_000, change_pct=1.0)
        self._set_company("DEM03", tier="SAFE", sector="FERTILIZER", price_p=10_000, volume=2_500_000, change_pct=1.0)
        self._seed_nccpl_sector("S0005", "CEMENT", 80_000_000.0)
        self._seed_nccpl_sector("S0007", "FERTILIZER", 30_000_000.0)

        # Verify Composite Alpha Score formula directly
        alpha, rvol_sc = scanner.composite_alpha_score(80.0, 100.0, 2.0)
        self.assertAlmostEqual(rvol_sc, 100.0, places=1)
        self.assertAlmostEqual(alpha, 0.50 * 80.0 + 0.30 * 100.0 + 0.20 * 100.0, places=1)

        strong = {"DEM01", "DEM02", "DEM03"}
        scores = {"DEM01": 84.0, "DEM02": 82.0, "DEM03": 76.0}
        orig_best, orig_get, orig_sc, orig_hz, orig_st = signals.best, signals.get_signal, scanner.score, horizon.classify, scanner._hist_stats
        signals.best = lambda sym: {"symbol": sym, "verdict": "STRONG BUY" if sym in strong else "NEUTRAL", "reliable": 1, "ma_buy": 10, "ma_sell": 2, "rsi": 55.0, "macd": 1.0}
        signals.get_signal = lambda sym, **k: {"symbol": sym, "verdict": "STRONG BUY" if sym in strong else "NEUTRAL", "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": scores.get(sym, 50.0), "ma_sell": 0, "rsi": 55.0, "macd": 1.0}
        scanner.score = lambda ma_buy, *a, **k: float(ma_buy or 0)
        scanner._hist_stats = lambda sym: (5.0, 1_000_000.0, 50_000_000.0)
        horizon.classify = lambda sym, comp=None, price=None, cfg=None, fetch_fund=False: {
            "symbol": sym, "price": 100.0, "horizon": "long", "fit": "full", "label": "Long-Term", "also": [],
            "cards": {h: dict(horizon.plan(h, 100.0, None, cfg), ok=True, why=["ok"]) for h in horizon.HORIZONS},
            "plan": horizon.plan("long", 100.0, None, cfg), "tech": {"atr": None}, "reasons": ["ok"], "active": True,
            "flow": {"known": True, "inflow_5d": 50_000_000.0, "sector": "Cement"},
        }
        self.addCleanup(lambda: (setattr(signals, "best", orig_best), setattr(signals, "get_signal", orig_get),
                                 setattr(scanner, "score", orig_sc), setattr(horizon, "classify", orig_hz),
                                 setattr(scanner, "_hist_stats", orig_st)))
        self._lab({})

        # With slots=2 and max_per_sector=2: MUST pick 1 Cement + 1 Fertilizer (distinct sectors first!), NOT 2 Cement!
        scanner.set_cfg(self.pid, {"budget": 2_000_000, "max_positions": 2, "risk": "all", "min_score": 65, "max_score": 95,
                                   "max_per_sector": 2, "max_buys_per_day": 5, "validate": False, "on": True, "pyramiding": False})
        self._wide(self.pid)
        res = scanner.scan(self.pid, force=True)
        bought_syms = [b["symbol"] for b in res["bought"]]
        self.assertEqual(len(bought_syms), 2)
        self.assertIn("DEM03", bought_syms)  # Fertilizer picked before 2nd Cement stock!
        self.assertEqual(len([s for s in bought_syms if s in ("DEM01", "DEM02")]), 1)

        # Turbo Alpha RelVol >= 2.0x priority: with slots=1, DEM03 (RelVol 2.5x) beats DEM01 (RelVol 1.0x) even with lower tech score
        pid2 = trading.create_profile("Turbo", 5_000_000)
        scanner.set_cfg(pid2, {"budget": 2_000_000, "max_positions": 1, "risk": "all", "min_score": 65, "max_score": 95,
                               "max_per_sector": 2, "max_buys_per_day": 5, "validate": False, "on": True,
                               "pyramiding": False, "relvol_priority": True})
        self._wide(pid2)
        res2 = scanner.scan(pid2, force=True)
        self.assertEqual([b["symbol"] for b in res2["bought"]], ["DEM03"])

    # 4. Market Regime Scaling (0.5x + NCCPL inflow gate in Downtrend vs 1.0x in Uptrend)
    def test_market_regime_scaling_downtrend_vs_uptrend(self):
        self._set_company("DEM01", tier="SAFE", sector="CEMENT", price_p=10_000, volume=1_000_000, change_pct=1.0)
        self._set_company("DEM02", tier="SAFE", sector="FERTILIZER", price_p=10_000, volume=1_000_000, change_pct=1.0)
        orig_best, orig_get, orig_sc, orig_hz, orig_st = signals.best, signals.get_signal, scanner.score, horizon.classify, scanner._hist_stats
        strong = {"DEM01", "DEM02"}
        signals.best = lambda sym: {"symbol": sym, "verdict": "STRONG BUY" if sym in strong else "NEUTRAL", "reliable": 1, "ma_buy": 10, "ma_sell": 2, "rsi": 55.0, "macd": 1.0}
        signals.get_signal = lambda sym, **k: {"symbol": sym, "verdict": "STRONG BUY" if sym in strong else "NEUTRAL", "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 80.0, "ma_sell": 0, "rsi": 55.0, "macd": 1.0}
        scanner.score = lambda ma_buy, *a, **k: float(ma_buy or 0)
        scanner._hist_stats = lambda sym: (5.0, 1_000_000.0, 50_000_000.0)
        flows_map = {"DEM01": {"known": True, "inflow_5d": 25_000_000.0, "sector": "Cement"},
                     "DEM02": {"known": True, "inflow_5d": -15_000_000.0, "sector": "Fertilizer"}}
        horizon.classify = lambda sym, comp=None, price=None, cfg=None, fetch_fund=False: {
            "symbol": sym, "price": 100.0, "horizon": "long", "fit": "full", "label": "Long-Term", "also": [],
            "cards": {h: dict(horizon.plan(h, 100.0, None, cfg), ok=True, why=["ok"]) for h in horizon.HORIZONS},
            "plan": horizon.plan("long", 100.0, None, cfg), "tech": {"atr": None}, "reasons": ["ok"], "active": True,
            "flow": flows_map.get(sym, {"known": False, "inflow_5d": None, "sector": "Other"}),
        }
        self.addCleanup(lambda: (setattr(signals, "best", orig_best), setattr(signals, "get_signal", orig_get),
                                 setattr(scanner, "score", orig_sc), setattr(horizon, "classify", orig_hz),
                                 setattr(scanner, "_hist_stats", orig_st)))
        self._lab({})

        # Downtrend: DEM02 (negative flow) is blocked; DEM01 (positive flow) is bought at 0.5x size
        self._seed_kse100_regime("downtrend")
        self.assertEqual(scanner.market_regime()["scale"], 0.5)
        scanner.set_cfg(self.pid, {"aggressiveness_mode": "balanced", "apply_mode": True, "budget": 4_000_000,
                                   "max_positions": 5, "validate": False, "on": True, "max_per_sector": 0, "max_sector_pct": 0})
        self._wide(self.pid)
        res_dn = scanner.scan(self.pid, force=True)
        self.assertEqual([b["symbol"] for b in res_dn["bought"]], ["DEM01"])
        dn_amount = res_dn["bought"][0]["amount"]
        row2 = next(r for r in res_dn["considered"] if r["symbol"] == "DEM02")
        self.assertIn("Downtrend", row2["result"])

        # Uptrend: deploys 1.0x full size (approx 2x Downtrend size!)
        pid_up = trading.create_profile("UpRegime", 5_000_000)
        self._seed_kse100_regime("uptrend")
        self.assertEqual(scanner.market_regime()["scale"], 1.0)
        scanner.set_cfg(pid_up, {"aggressiveness_mode": "balanced", "apply_mode": True, "budget": 4_000_000,
                                 "max_positions": 5, "validate": False, "on": True, "max_per_sector": 0, "max_sector_pct": 0})
        self._wide(pid_up)
        res_up = scanner.scan(pid_up, force=True)
        up_amount = next(b["amount"] for b in res_up["bought"] if b["symbol"] == "DEM01")
        self.assertAlmostEqual(up_amount / dn_amount, 2.0, delta=0.1)

    # 5. Pyramiding: 50% initial tranche + 50% add-on at +2.5% gain -> stop raised to entry breakeven
    def test_pyramiding_scales_into_winner_and_raises_stop_to_breakeven(self):
        self._seed_kse100_regime("uptrend")
        self._set_company("DEM01", tier="SAFE", sector="CEMENT", price_p=10_000, volume=1_000_000, change_pct=1.0, quote_updated=util.iso())
        orig_best, orig_get, orig_sc, orig_hz, orig_st = signals.best, signals.get_signal, scanner.score, horizon.classify, scanner._hist_stats
        verdict_box = {"v": "STRONG BUY"}
        signals.best = lambda sym: {"symbol": sym, "verdict": verdict_box["v"] if sym == "DEM01" else "NEUTRAL", "reliable": 1, "ma_buy": 10, "ma_sell": 2, "rsi": 55.0, "macd": 1.0}
        signals.get_signal = lambda sym, **k: {"symbol": sym, "verdict": verdict_box["v"] if sym == "DEM01" else "NEUTRAL", "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 80.0, "ma_sell": 0, "rsi": 55.0, "macd": 1.0}
        scanner.score = lambda ma_buy, *a, **k: float(ma_buy or 0)
        scanner._hist_stats = lambda sym: (5.0, 1_000_000.0, 50_000_000.0)
        horizon.classify = lambda sym, comp=None, price=None, cfg=None, fetch_fund=False: {
            "symbol": sym, "price": 100.0, "horizon": "long", "fit": "full", "label": "Long-Term", "also": [],
            "cards": {h: dict(horizon.plan(h, 100.0, None, cfg), ok=True, why=["ok"]) for h in horizon.HORIZONS},
            "plan": horizon.plan("long", 100.0, None, cfg), "tech": {"atr": None}, "reasons": ["ok"], "active": True,
            "flow": {"known": True, "inflow_5d": 50_000_000.0, "sector": "Cement"},
        }
        self.addCleanup(lambda: (setattr(signals, "best", orig_best), setattr(signals, "get_signal", orig_get),
                                 setattr(scanner, "score", orig_sc), setattr(horizon, "classify", orig_hz),
                                 setattr(scanner, "_hist_stats", orig_st)))
        self._lab({})

        scanner.set_cfg(self.pid, {"aggressiveness_mode": "aggressive", "apply_mode": True, "budget": 2_000_000,
                                   "max_positions": 5, "validate": False, "on": True, "max_per_sector": 0, "max_sector_pct": 0})
        self._wide(self.pid)
        res = scanner.scan(self.pid, force=True)
        self.assertEqual(len(res["bought"]), 1)
        b = res["bought"][0]
        self.assertTrue(b["pyramiding"])
        init_shares = b["shares"]
        target_shares = b["target_shares"]
        self.assertEqual(init_shares, target_shares // 2)
        h_before = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        self.assertLess(h_before["stop_p"], 10_000)

        # Price up +1.5% (< +2.5%): no add-on yet
        self._set_company("DEM01", price_p=10_150, quote_updated=util.iso())
        pyr0 = pipeline.pyramid_addons(self.pid, trading.get_profile(self.pid), scanner.get_cfg(self.pid), lambda t, k: None)
        self.assertEqual(pyr0["added"], [])

        # Price up +3.0% (>= +2.5%) with intact BUY verdict: adds remaining 50% tranche and raises stop to breakeven!
        verdict_box["v"] = "BUY"
        self._set_company("DEM01", price_p=10_300, quote_updated=util.iso())
        pyr1 = pipeline.pyramid_addons(self.pid, trading.get_profile(self.pid), scanner.get_cfg(self.pid), lambda t, k: None)
        self.assertEqual(len(pyr1["added"]), 1)
        h_after = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        self.assertEqual(h_after["shares"], target_shares)
        self.assertGreaterEqual(h_after["stop_p"], 10_000)  # raised to entry breakeven!
        self.assertLess(h_after["stop_p"], 10_300)

        # Calling again does not double-add
        pyr2 = pipeline.pyramid_addons(self.pid, trading.get_profile(self.pid), scanner.get_cfg(self.pid), lambda t, k: None)
        self.assertEqual(pyr2["added"], [])

    # 6. Two-Stage Asymmetric Exit (Stage 1 partial lock + breakeven stop; Stage 2 dynamic trail / STRONG SELL / negative NCCPL flow)
    def test_two_stage_asymmetric_exit_short_medium_and_flow_reversal(self):
        sold, notes = [], []

        def sell(h, why, source):
            sold.append((h["symbol"], h["shares"], why))
            trading.place_order(self.pid, h["symbol"], "SELL", h["shares"], source, why)

        note = lambda t, k: notes.append((t, k))
        p = trading.get_profile(self.pid)

        # A) Short-Term position: hits +6% target -> Stage 1 sells 50%, stop -> breakeven, activates 2.5% dynamic trail!
        self._set_company("DEM01", price_p=10_000, change_pct=0.0, sector="CEMENT", quote_updated=util.iso())
        trading.place_order(self.pid, "DEM01", "BUY", 100, "AUTOPILOT", "short buy",
                            stop_p=9_750, target_p=10_600, horizon="short", trail_pct=None)
        self._set_company("DEM01", price_p=10_650, quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertEqual(sold[-1][1], 50)
        self.assertIn("Stage 1 partial take-profit", sold[-1][2])
        h1 = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        self.assertEqual(h1["shares"], 50)
        self.assertEqual(h1["target_hit"], 1)
        self.assertGreaterEqual(h1["stop_p"], 10_000)  # risk-free breakeven
        self.assertEqual(h1["trail_pct"], 2.5)         # Short-Term Stage 2 dynamic trail
        # Runner rallies to 120 (+20% — no 5% ceiling!), peak tracked, then pulls back 3% (> 2.5% trail) -> Stage 2 exit!
        self._set_company("DEM01", price_p=12_000, quote_updated=util.iso())
        horizon.track_peaks()
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 0)
        self._set_company("DEM01", price_p=11_640, quote_updated=util.iso())  # 3% below 120 -> triggers 2.5% trail (117.00)
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertEqual(sold[-1][1], 50)
        self.assertIn("trailing stop", sold[-1][2])
        self.assertIsNone(db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,)))

        # B) Stage 2 runner exits immediately when NCCPL 5-day institutional sector flow turns sharply negative
        self._set_company("DEM02", price_p=10_000, change_pct=0.0, sector="FERTILIZER", quote_updated=util.iso())
        trading.place_order(self.pid, "DEM02", "BUY", 40, "AUTOPILOT", "med buy",
                            stop_p=9_500, target_p=11_500, horizon="medium", trail_pct=5.0)
        self._set_company("DEM02", price_p=11_600, quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)     # Stage 1 sells 20
        self.assertEqual(db.row("SELECT shares, target_hit FROM holdings WHERE profile_id=? AND symbol='DEM02'", (self.pid,)), {"shares": 20, "target_hit": 1})
        self._seed_nccpl_sector("S0007", "FERTILIZER", -150_000_000.0)
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)     # Stage 2 immediate exit on sharp negative NCCPL flow!
        self.assertEqual(sold[-1][1], 20)
        self.assertIn("sharply negative", sold[-1][2])

        # C) Stage 2 runner exits immediately when Verdict flips to STRONG SELL
        self._set_company("DEM03", price_p=10_000, change_pct=0.0, sector="COMMERCIAL BANKS", quote_updated=util.iso())
        trading.place_order(self.pid, "DEM03", "BUY", 20, "AUTOPILOT", "long buy",
                            stop_p=9_200, target_p=12_500, horizon="long", trail_pct=8.0)
        self._set_company("DEM03", price_p=12_600, quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)     # Stage 1 sells 10
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO signals(symbol,source,ts,verdict,reliable) VALUES('DEM03','demo',?,'STRONG SELL',1)", (util.iso(),))
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)     # Stage 2 exits remaining 10 on STRONG SELL
        self.assertIn("STRONG SELL", sold[-1][2])

        # D) Partial Take-Profit toggle OFF sells 100% at target
        scanner.set_cfg(self.pid, {"hz_short_partial": False})
        self._set_company("DEM04", price_p=10_000, change_pct=0.0, quote_updated=util.iso())
        trading.place_order(self.pid, "DEM04", "BUY", 20, "AUTOPILOT", "full tp",
                            stop_p=9_750, target_p=10_600, horizon="short")
        self._set_company("DEM04", price_p=10_650, quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertEqual(sold[-1][1], 20)
        self.assertIsNone(db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM04'", (self.pid,)))

    # 7. UI & Chart.js local bundle verification
    def test_ui_renders_aggressiveness_weekly_chart_and_horizons(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        for needle in (
            "/static/js/chart.umd.min.js",
            'id="aggPanel"', 'data-mode="conservative"', 'data-mode="balanced"', 'data-mode="aggressive"', 'data-mode="turbo"',
            'id="advDrawer"', "Advanced Parameters",
            'id="wkPerfPanel"', 'id="wkPerfCanvas"', 'id="wkSumStrip"', "Net Weekly Return %", "Win Rate %", "Profit Factor",
            'id="hzRShort"', 'id="hzPShort"', 'id="hzPMedium"', 'id="hzPLong"', "Partial Take-Profit",
            "/api/performance/", "renderWeeklyChart",
        ):
            self.assertIn(needle, html, needle)
        # Verify static Chart.js bundle is served cleanly with executable JS MIME type (never text/plain on Windows)
        js = c.get("/static/js/chart.umd.min.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn("javascript", js.content_type)
        self.assertNotIn("text/plain", js.content_type)
        self.assertGreater(len(js.data), 100_000)
        js.close()


if __name__ == "__main__":
    unittest.main()
