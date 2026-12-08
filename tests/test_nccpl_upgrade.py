"""Tests for the upgraded NCCPL XML parser, granular 4-group analytics, NDM block deals,
FUT positioning & divergence signals, BNB debt isolation, and Market Data UI."""
import unittest
from pathlib import Path

from tests.test_core import Base
from psx_app import db, horizon, nccpl, scanner, signals, topstocks, trading, util, web

REAL_XML = Path(__file__).resolve().parent / "data" / "NCCPL_FIPI_LIPI_20261205.xml"


class TestNccplFullUpgrade(Base):
    def setUp(self):
        super().setUp()
        self.xml = REAL_XML.read_text(encoding="utf-8")
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)

    def test_full_xml_parses_all_five_markets_client_groups_and_implied_prices(self):
        parsed = nccpl.parse_xml(self.xml)
        self.assertEqual(parsed["date"], "2026-12-04")
        sec = [r for r in parsed["flows"] if r["kind"].endswith("_sector")]
        markets = {r["market"] for r in sec}
        self.assertEqual(markets, {"REG", "FUT", "NDM", "GEM", "BNB"})
        # No TOTAL / GRAND-TOTAL rows stored in sector tables
        self.assertFalse(any(r["market"] in nccpl.TOTALS or r["client"] == "ALL" for r in sec))

        nccpl.save(parsed)
        # Idempotent re-save: exact same count
        cnt1 = db.row("SELECT COUNT(*) n FROM nccpl_flows")["n"]
        nccpl.save(parsed)
        cnt2 = db.row("SELECT COUNT(*) n FROM nccpl_flows")["n"]
        self.assertEqual(cnt1, cnt2)
        self.assertEqual(cnt1, 226)

        # Verify client_group and implied_buy_px / implied_sell_px stored in SQLite
        fc_ndm = db.row("SELECT * FROM nccpl_flows WHERE date='2026-12-04' AND kind='fipi_sector' AND client='FOREIGN CORPORATES' AND sec_code='S0026' AND market='NDM'")
        self.assertIsNotNone(fc_ndm)
        self.assertEqual(fc_ndm["client_group"], "foreign_smart")
        self.assertAlmostEqual(fc_ndm["net_val"], -510_503_350.0, places=1)
        self.assertAlmostEqual(fc_ndm["implied_sell_px"], round(510_503_350.0 / 1_646_785.0, 2), places=2)  # ~PKR 310.00

        comp_ndm = db.row("SELECT * FROM nccpl_flows WHERE date='2026-12-04' AND kind='lipi_sector' AND client='COMPANIES' AND sec_code='S0026' AND market='NDM'")
        self.assertIsNotNone(comp_ndm)
        self.assertEqual(comp_ndm["client_group"], "local_inst")
        self.assertAlmostEqual(comp_ndm["net_val"], 907_380_000.0, places=1)
        self.assertAlmostEqual(comp_ndm["implied_buy_px"], round(1_430_400_000.0 / 4_425_000.0, 2), places=2)  # ~PKR 323.25

    def test_summary_kpis_4group_sectors_ndm_deals_fut_positioning_and_bnb_isolation(self):
        nccpl.import_xml(self.xml, "NCCPL_FIPI_LIPI_20261205.xml")
        s = nccpl.summary()
        fl = s["flows"]

        # 1) Top KPI strip
        kpis = fl["kpis"]
        self.assertAlmostEqual(kpis["net_equity_flow_pkr"], 637_675_072.0, places=0)
        self.assertGreater(kpis["bnb_liquidity_shift_pkr"], 25_000_000_000.0)      # PKR ~26.04B bond shift
        self.assertEqual(kpis["bnb_top_buyer"]["client"], "MUTUAL FUNDS")
        self.assertEqual(kpis["bnb_top_seller"]["client"], "BANKS / DFI")
        self.assertGreater(kpis["ndm_total_pkr"], 2_000_000_000.0)               # PKR ~2.21B NDM block deals
        self.assertGreater(kpis["ndm_deal_count"], 5)

        # 2) Strict BNB isolation from equity sector scores and sector table
        self.assertNotIn("S0036", nccpl.sector_flows()["sectors"])
        self.assertNotIn("Debt Market", [x["sector"] for x in fl["sectors"]])
        self.assertNotIn("S0036", [x["sec_code"] for x in fl["sectors"]])
        self.assertNotIn("S0036", [x["sec_code"] for x in fl["ndm_deals"]])
        self.assertNotIn("S0036", [x["sec_code"] for x in fl["fut_positioning"]])

        # 3) 4-group Cash REG sector moves + Implied Avg Buy Price
        banks = next(x for x in fl["sectors"] if x["sec_code"] == "S0026")
        for col in ("foreign_smart", "local_inst", "broker_prop", "retail", "implied_buy_px"):
            self.assertIn(col, banks)
        self.assertIsNotNone(banks["implied_buy_px"])
        self.assertGreater(banks["implied_buy_px"], 10.0)
        # Verify 4 groups sum to zero-sum cash market balance (foreign_smart + local_inst + broker_prop + retail ~ 0)
        total_4 = banks["foreign_smart"] + banks["local_inst"] + banks["broker_prop"] + banks["retail"]
        self.assertAlmostEqual(total_4, 0.0, delta=50.0)

        # 4) Negotiated Block Deals (NDM) Today
        ndm = fl["ndm_deals"]
        self.assertTrue(any(d["client"] == "COMPANIES" and d["sec_code"] == "S0026" and d["net_val"] > 900_000_000 for d in ndm))
        self.assertTrue(any(d["client"] == "FOREIGN CORPORATES" and d["sec_code"] == "S0026" and d["net_val"] < -500_000_000 for d in ndm))
        for d in ndm:
            self.assertIsNotNone(d["implied_deal_px"])

        # 5) Futures (FUT) Positioning by Sector
        fut = fl["fut_positioning"]
        self.assertGreaterEqual(len(fut), 8)
        cem_fut = next(x for x in fut if x["sec_code"] == "S0005")
        self.assertLess(cem_fut["individuals_net"], 0)       # Individuals net sold Cement FUT (-37.8M)
        self.assertGreater(cem_fut["broker_prop_net"], 0)    # Broker prop net bought Cement FUT (+25.1M)
        self.assertGreater(cem_fut["overseas_net"], 0)       # Overseas net bought Cement FUT (+43.5M)

    def test_futures_divergence_crowding_warning_and_aligned_boost_in_topstocks_and_scanner(self):
        self.seed()
        ds = util.now_pkt().date().isoformat()
        with db.tx() as c:
            # S0005 (Cement): Institutions SOLD REG (-50M) while Individuals SURGED FUT (+40M) -> Leveraged Retail Crowding!
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,client_group) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ds, "lipi_sector", "MUTUAL FUNDS", "S0005", "Cement", "REG", 1000, 100_000, -500_000, -50_100_000, -499_000, -50_000_000.0, 0, "local_inst"))
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,client_group) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ds, "lipi_sector", "INDIVIDUALS", "S0005", "Cement", "FUT", 400_000, 40_000_000, 0, 0, 400_000, 40_000_000.0, 0, "retail"))

            # S0007 (Fertilizer): Institutions BOUGHT REG (+50M) AND Broker Prop + Overseas BOUGHT FUT (+30M) -> REG+FUT Aligned Boost!
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,client_group) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ds, "lipi_sector", "MUTUAL FUNDS", "S0007", "Fertilizer", "REG", 250_000, 50_000_000, 0, 0, 250_000, 50_000_000.0, 0, "local_inst"))
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,client_group) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ds, "lipi_sector", "BROKER PROPRIETARY TRADING", "S0007", "Fertilizer", "FUT", 100_000, 20_000_000, 0, 0, 100_000, 20_000_000.0, 0, "broker_prop"))
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,client_group) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ds, "fipi_sector", "OVERSEAS PAKISTANI", "S0007", "Fertilizer", "FUT", 50_000, 10_000_000, 0, 0, 50_000, 10_000_000.0, 0, "foreign_smart"))

            # S0036 (Debt Market BNB): Huge PKR 25B bond flow MUST NOT distort maxabs or enter equity sector flows!
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,buy_vol,buy_val,sell_vol,sell_val,net_vol,net_val,usd,client_group) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ds, "lipi_sector", "MUTUAL FUNDS", "S0036", "Debt Market", "BNB", 5_000_000, 25_000_000_000, 0, 0, 5_000_000, 25_000_000_000.0, 0, "local_inst"))

        fl = nccpl.sector_flows(5)
        self.assertNotIn("S0036", fl["sectors"])
        self.assertTrue(fl["sectors"]["S0005"]["fut_crowding"])
        self.assertEqual(fl["sectors"]["S0005"]["fut_signal"], "crowding")
        self.assertTrue(fl["sectors"]["S0007"]["fut_aligned"])
        self.assertEqual(fl["sectors"]["S0007"]["fut_signal"], "aligned")

        # Verify topstocks._flow_for applies crowding warning & aligned boost and ignores PKR 25B BNB
        maxabs = max(abs(s["inst"]) for s in fl["sectors"].values())
        self.assertEqual(maxabs, 50_000_000.0)  # NOT 25B!
        pts_crowd, d_crowd = topstocks._flow_for({"sector": "0804"}, fl, maxabs)
        pts_align, d_align = topstocks._flow_for({"sector": "0809"}, fl, maxabs)
        self.assertTrue(d_crowd["fut_crowding"])
        self.assertIn("Leveraged Retail Crowding", d_crowd["fut_note"])
        self.assertEqual(pts_crowd, 0.0)        # base 0 - 10 clamped to 0
        self.assertTrue(d_align["fut_aligned"])
        self.assertEqual(pts_align, 100.0)      # base 100 + 10 clamped to 100

        # Verify scanner applies +5 REG+FUT aligned boost and -5 crowding penalty on Composite Alpha Score
        pid = trading.create_profile("FutScan", 5_000_000)
        with db.tx() as c:
            c.execute("UPDATE companies SET tier='SAFE', sector='0804', price_p=10000, volume=1000000, change_pct=1.0 WHERE symbol='DEM01'")
            c.execute("UPDATE companies SET tier='SAFE', sector='0809', price_p=10000, volume=1000000, change_pct=1.0 WHERE symbol='DEM02'")
        orig_best, orig_get, orig_sc, orig_hz, orig_st = signals.best, signals.get_signal, scanner.score, horizon.classify, scanner._hist_stats
        strong = {"DEM01", "DEM02"}
        signals.best = lambda sym: {"symbol": sym, "verdict": "STRONG BUY" if sym in strong else "NEUTRAL", "reliable": 1, "ma_buy": 10, "ma_sell": 2, "rsi": 55.0, "macd": 1.0}
        signals.get_signal = lambda sym, **k: {"symbol": sym, "verdict": "STRONG BUY" if sym in strong else "NEUTRAL", "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 78.0, "ma_sell": 0, "rsi": 55.0, "macd": 1.0}
        scanner.score = lambda ma_buy, *a, **k: float(ma_buy or 0)
        scanner._hist_stats = lambda sym: (5.0, 1_000_000.0, 50_000_000.0)
        horizon.classify = lambda sym, comp=None, price=None, cfg=None, fetch_fund=False: {
            "symbol": sym, "price": 100.0, "horizon": "long", "fit": "full", "label": "Long-Term", "also": [],
            "cards": {h: dict(horizon.plan(h, 100.0, None, cfg), ok=True, why=["ok"]) for h in horizon.HORIZONS},
            "plan": horizon.plan("long", 100.0, None, cfg), "tech": {"atr": None}, "reasons": ["ok"], "active": True,
            "flow": {"known": True, "inflow_5d": 50_000_000.0, "sector": "Test"},
        }
        self.addCleanup(lambda: (setattr(signals, "best", orig_best), setattr(signals, "get_signal", orig_get),
                                 setattr(scanner, "score", orig_sc), setattr(horizon, "classify", orig_hz),
                                 setattr(scanner, "_hist_stats", orig_st)))
        self._lab({})
        scanner.set_cfg(pid, {"budget": 1_000_000, "max_positions": 1, "risk": "all", "min_score": 65, "max_score": 95,
                              "validate": False, "on": True, "regime_scaling": False})
        self._wide(pid)
        res = scanner.scan(pid, force=True)
        r_cem = next(r for r in res["considered"] if r["symbol"] == "DEM01")
        r_fert = next(r for r in res["considered"] if r["symbol"] == "DEM02")
        self.assertTrue(r_cem["fut_crowding"])
        self.assertTrue(r_fert["fut_aligned"])
        self.assertGreater(r_fert["alpha"], r_cem["alpha"])
        self.assertEqual([b["symbol"] for b in res["bought"]], ["DEM02"])

    def test_market_data_ui_and_api_render_all_new_nccpl_sections(self):
        nccpl.import_xml(self.xml, "NCCPL_FIPI_LIPI_20261205.xml")
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        api_res = c.get("/api/nccpl").get_json()
        fl = api_res["summary"]["flows"]
        self.assertIn("kpis", fl)
        self.assertIn("ndm_deals", fl)
        self.assertIn("fut_positioning", fl)
        html = c.get("/").get_data(as_text=True)
        for needle in (
            "Net Equity Flow (PKR)",
            "Debt / BNB Liquidity Shift (PKR)",
            "Total Block Deals NDM (PKR)",
            "Local Institutions Net (Funds/Banks/Ins)",
            "Broker Prop Net",
            "Retail (Individuals) Net",
            "Implied Avg Buy Price (PKR)",
            "Negotiated Block Deals (NDM) Today",
            "Futures (FUT) Positioning by Sector",
            "Leveraged Retail Crowding",
            "REG+FUT Aligned",
            'id="ncLatestOnly"',
            "08:45",
        ):
            self.assertIn(needle, html, needle)

    def test_daily_0845_scheduler_picks_latest_file_only_and_retries_if_busy(self):
        import os
        import time
        from datetime import datetime
        from psx_app import config

        inbox = config.DATA_DIR / "nccpl_inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        T = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=config.TZ)

        def drop(name, day, net, age=60):
            body = (
                f"<NCCPL><Tab name='FIPI Normal'><Filters fipiNormalDateFilter='{day}'/>"
                "<Headers><Header>CLIENT TYPE</Header><Header>MARKET TYPE</Header><Header>BUY VOLUME</Header>"
                "<Header>BUY VALUE - PKR</Header><Header>SELL VOLUME</Header><Header>SELL VALUE - PKR</Header>"
                "<Header>NET VOLUME</Header><Header>NET VALUE - PKR</Header><Header>USD</Header></Headers>"
                f"<Rows><Row><Cell>X</Cell><Cell>GRAND-TOTAL</Cell><Cell>1</Cell><Cell>2</Cell>"
                f"<Cell>(3)</Cell><Cell>(4)</Cell><Cell>1</Cell><Cell>{net}</Cell><Cell>1</Cell></Row></Rows></Tab></NCCPL>"
            )
            f = inbox / name
            f.write_text(body, encoding="utf-8")
            ts = time.time() - age
            os.utime(f, (ts, ts))
            return f

        self.assertEqual(nccpl.scan_times(), [(8, 45)])
        self.assertTrue(nccpl.inbox_status()["latest_only"])

        # Put 3 XML files in the inbox; scheduled 08:45 run MUST pick ONLY the latest one (20261208)
        nccpl._scan_boot["done"] = True
        self.addCleanup(nccpl._scan_boot.update, done=True)
        drop("NCCPL_FIPI_LIPI_20261206.xml", "2026-12-05", 100)
        drop("NCCPL_FIPI_LIPI_20261207.xml", "2026-12-06", 200)
        drop("NCCPL_FIPI_LIPI_20261208.xml", "2026-12-07", 300)

        self.assertIsNone(nccpl.maybe_scan(T(8, 8, 44)))
        r = nccpl.maybe_scan(T(8, 8, 45))
        self.assertEqual(r["read"], 1)
        self.assertEqual(r["picked"], ["NCCPL_FIPI_LIPI_20261208.xml"])
        self.assertEqual(db.rows("SELECT date, net_val FROM nccpl_flows"), [{"date": "2026-12-07", "net_val": 300.0}])
        self.assertIsNone(nccpl.maybe_scan(T(8, 8, 46)))

        # Next morning (including weekend/Saturday): if latest file is still being written at 08:45, wait & retry at 08:47
        f_new = drop("NCCPL_FIPI_LIPI_20261209.xml", "2026-12-08", 450, age=0)
        r_wait = nccpl.maybe_scan(T(9, 8, 45))
        self.assertEqual((r_wait["read"], r_wait["waiting"]), (0, 1))
        os.utime(f_new, (time.time() - 60, time.time() - 60))
        r_retry = nccpl.maybe_scan(T(9, 8, 47))
        self.assertEqual(r_retry["read"], 1)
        self.assertEqual(r_retry["picked"], ["NCCPL_FIPI_LIPI_20261209.xml"])
        self.assertEqual(db.row("SELECT net_val FROM nccpl_flows WHERE date='2026-12-08'")["net_val"], 450.0)


if __name__ == "__main__":
    unittest.main()
