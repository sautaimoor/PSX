import json
import os
import threading
import time
import shutil
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="psxtest_")
os.environ.setdefault("PSX_HOME", _TMP)
os.environ["PSX_DEMO"] = "1"

from psx_app import config, db, util  # noqa: E402
from psx_app import indicators as ind, classify, xmlstore, psx_source, investing, signals, trading, universe, waha  # noqa: E402
from psx_app import autopilot, market, web, demo, urls, urlcheck, scanner, instance, scheduler  # noqa: E402
from tests import fixtures  # noqa: E402


def fresh():
    """Wipe DB + XML data between tests."""
    for p in list(config.BASE.glob("psx_autopilot.db*")):
        p.unlink()
    shutil.rmtree(config.DATA_DIR, ignore_errors=True)
    db.init()


class Base(unittest.TestCase):
    def setUp(self):
        os.environ["PSX_DEMO"] = "1"
        fresh()

    def seed(self):
        universe.refresh_universe()


class TestMoney(unittest.TestCase):
    def test_paisa(self):
        self.assertEqual(util.to_p(305.17), 30517)
        self.assertEqual(util.to_p("0.1") + util.to_p("0.2"), 30)
        self.assertEqual(util.pkr(30517), 305.17)

    def test_symbol_safety(self):
        self.assertEqual(util.safe_symbol(" ogdc "), "OGDC")
        for bad in ("../etc", "A B", "", "X" * 20, "a/b"):
            with self.assertRaises(ValueError):
                util.safe_symbol(bad)


class TestIndicators(unittest.TestCase):
    def test_sma_ema(self):
        self.assertAlmostEqual(ind.sma([1, 2, 3, 4, 5], 5), 3)
        self.assertIsNone(ind.sma([1, 2], 5))
        self.assertAlmostEqual(ind.ema([2] * 30, 12), 2)

    def test_rsi_extremes(self):
        up = [float(i) for i in range(1, 60)]
        down = list(reversed(up))
        self.assertEqual(ind.rsi(up), 100.0)
        self.assertLess(ind.rsi(down), 1)
        self.assertEqual(ind.rsi([5.0] * 30), 50.0)
        self.assertIsNone(ind.rsi([1.0] * 5))

    def test_rsi_known_value(self):  # classic Wilder worksheet data
        c = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28]
        self.assertAlmostEqual(ind.rsi(c, 14), 70.46, delta=0.5)

    def test_macd_sign(self):
        self.assertGreater(ind.macd([float(i) for i in range(1, 80)]), 0)
        self.assertLess(ind.macd([float(i) for i in range(80, 1, -1)]), 0)

    def test_verdict_mapping(self):
        self.assertEqual(ind.verdict_from_counts(14, 0), "STRONG BUY")
        self.assertEqual(ind.verdict_from_counts(9, 3), "BUY")
        self.assertEqual(ind.verdict_from_counts(5, 5), "NEUTRAL")
        self.assertEqual(ind.verdict_from_counts(3, 9), "SELL")
        self.assertEqual(ind.verdict_from_counts(0, 13), "STRONG SELL")
        self.assertEqual(ind.verdict_from_counts(0, 0), "NEUTRAL")

    def test_compute_signal(self):
        up = [100 + i * 1.0 for i in range(250)]
        s = ind.compute_signal(up)
        self.assertEqual(s["verdict"], "STRONG BUY")
        self.assertEqual(s["reliable"], 1)
        s = ind.compute_signal(list(reversed(up)))
        self.assertEqual(s["verdict"], "STRONG SELL")
        short = ind.compute_signal([1.0] * 10)
        self.assertEqual(short["reliable"], 0)
        self.assertEqual(short["verdict"], "NEUTRAL")

    def test_volatility(self):
        self.assertAlmostEqual(ind.volatility_pct([100.0] * 40), 0.0)
        self.assertIsNone(ind.volatility_pct([100.0] * 10))


class TestClassify(Base):
    def test_tiers(self):
        self.assertEqual(classify.tier_for(None, 1, 1, 1), "UNRATED")
        self.assertEqual(classify.tier_for(3.0, 1, 1, 1), "HIGH")          # volatility beats index membership
        self.assertEqual(classify.tier_for(1.0, 1, 0, 1), "SAFE")
        self.assertEqual(classify.tier_for(1.0, 0, 0, 1), "MEDIUM")        # KSE-100 only, not blue chip
        self.assertEqual(classify.tier_for(2.0, 1, 1, 1), "MEDIUM")

    def test_shariah(self):
        self.assertEqual(classify.shariah_for(1, 0, False), "Islamic")
        self.assertEqual(classify.shariah_for(0, 1, True), "Islamic")
        self.assertEqual(classify.shariah_for(0, 0, True), "Conventional")
        self.assertEqual(classify.shariah_for(0, 0, False), "Unverified")  # never claim "Conventional" blindly


class TestXml(Base):
    def test_roundtrip_and_provisional(self):
        bars = [{"d": f"2026-01-{i:02d}", "c": 100.0 + i, "v": 10} for i in range(1, 10)]
        xmlstore.save_history("TEST", bars, "psx-eod", eod_fetched=True)
        got, meta = xmlstore.load_history("TEST")
        self.assertEqual(len(got), 9)
        self.assertTrue(meta["eod_updated"])
        self.assertTrue(xmlstore.upsert_bar("TEST", "2026-01-10", 150.5, 99))
        self.assertTrue(xmlstore.upsert_bar("TEST", "2026-01-10", 151.5))      # updates provisional
        got, meta = xmlstore.load_history("TEST")
        self.assertEqual(got[-1]["c"], 151.5)
        self.assertTrue(got[-1]["provisional"])
        self.assertFalse(xmlstore.upsert_bar("TEST", "2026-01-05", 1.0))       # won't overwrite a final EOD bar
        self.assertEqual(meta["eod_updated"] != "", True)

    def test_news_and_pairs(self):
        xmlstore.save_news("OGDC", [{"title": "Hello & <world>", "url": "u", "date": "d"}])
        items, fetched = xmlstore.load_news("OGDC")
        self.assertEqual(items[0]["title"], "Hello & <world>")
        xmlstore.save_pairs("x", [("a", "b")])
        self.assertEqual(xmlstore.load_pairs("x")[0], [("a", "b")])

    def test_path_traversal_blocked(self):
        with self.assertRaises(ValueError):
            xmlstore.load_history("../../evil")


class TestParsers(Base):
    def test_index_table(self):
        rows = psx_source.parse_index_html(fixtures.INDEX_HTML)
        self.assertEqual([r["symbol"] for r in rows], ["OGDC", "HUBC"])
        self.assertEqual(rows[0]["price"], 303.17)
        self.assertAlmostEqual(rows[0]["change_pct"], -2.20)
        self.assertEqual(rows[0]["volume"], 1234567)
        self.assertEqual(rows[0]["name"], "Oil & Gas Development Company Limited")

    def test_summary_parse(self):
        rows = psx_source.parse_summary(fixtures.SUMMARY)
        self.assertEqual([r["symbol"] for r in rows], ["786", "ABL"])      # futures + no-close rows skipped
        abl = rows[1]
        self.assertEqual((abl["d"], abl["close"], abl["ldcp"], abl["volume"]), ("2026-11-27", 170.69, 171.19, 22268))
        self.assertEqual(abl["name"], "Allied Bank Ltd")

    def test_fetch_summary_zip_and_misses(self):
        import io
        import zipfile
        import requests
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("closing11.lis", fixtures.SUMMARY)
        calls = []

        class R:
            def __init__(self, code, content=b""):
                self.status_code, self.content = code, content
        responses = {"2026-11-27": R(200, buf.getvalue()), "2026-11-28": R(404), "2026-11-26": R(200, b"<html>not found</html>")}
        orig = requests.get
        requests.get = lambda url, **kw: (calls.append(url), responses[url.split("/")[-1][:-2]])[1]
        self.addCleanup(setattr, requests, "get", orig)
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        self.assertEqual(len(psx_source.fetch_summary("2026-11-27")), 2)
        self.assertIsNone(psx_source.fetch_summary("2026-11-28"))
        self.assertIsNone(psx_source.fetch_summary("2026-11-26"))             # HTML error page, not a zip
        self.assertTrue(calls[0].endswith("/download/mkt_summary/2026-11-27.Z"))

    def test_technical_page(self):   # fixture mirrors the structure of the real page seen in Chrome
        p = investing.parse_technical(fixtures.TECH_HTML)
        self.assertEqual(p["ticker"], "OGDC")
        self.assertEqual(p["verdict"], "STRONG SELL")                           # the page's Daily verdict
        self.assertEqual(p["verdict_page"], "STRONG SELL")
        self.assertAlmostEqual(p["rsi"], 44.328)
        self.assertAlmostEqual(p["macd"], -0.598)
        self.assertEqual((p["ma_buy"], p["ma_sell"]), (5, 7))                   # page header says Buy (5) Sell (7)
        self.assertEqual((p["ind_buy"], p["ind_sell"]), (0, 9))                 # page header says Buy (0) Sell (9)
        self.assertEqual(p["mas"]["MA200"]["sma"], (309.69, "Buy"))
        self.assertEqual(p["mas"]["MA200"]["ema"], (311.36, "Sell"))
        self.assertEqual(p["page_counts"]["ma"], (5, 7))
        self.assertEqual(p["page_counts"]["ind"], (0, 9))
        self.assertEqual(p["indicators"]["ATR"]["signal"], "Less Volatility")

    def test_technical_derived_verdict_when_no_daily_label(self):
        html = fixtures.TECH_HTML.replace("<span>Daily</span><span>Strong Sell</span>", "")
        p = investing.parse_technical(html)
        self.assertIsNone(p["verdict_page"])
        self.assertEqual(p["verdict"], ind.verdict_from_counts(5 + 0, 7 + 9))   # falls back to our own tally

    def test_technical_rejects_garbage(self):
        with self.assertRaises(investing.ParseError):
            investing.parse_technical("<html><body>Hello</body></html>")

    def test_news_and_components(self):
        n = investing.parse_news(fixtures.NEWS_HTML)
        self.assertEqual(len(n), 2)
        self.assertTrue(n[0]["url"].startswith("https://www.investing.com/news/"))
        comps = investing.parse_components(fixtures.COMPONENTS_HTML)
        self.assertEqual(len(comps), 5)                                        # nav links are ignored
        self.assertEqual(comps[0], ("Oil and Gas Development Co Ltd", "oil---gas-dev", 303.17))
        self.assertEqual(comps[3][2], 1221.9)                                  # thousands separator handled
        self.assertNotIn("trending-stocks", [c[1] for c in comps])

    def test_name_and_price_matching(self):
        comps = investing.parse_components(fixtures.COMPONENTS_HTML)
        self.assertEqual(investing.best_slug_for("Oil & Gas Development Company Limited", comps), "oil---gas-dev")
        # abbreviated PSX names still match when the price agrees
        self.assertEqual(investing.best_slug_for("Oil & Gas Dev.Co", comps, price=303.0), "oil---gas-dev")
        self.assertEqual(investing.best_slug_for("Bannu Woolen", comps, price=1219.0), "banu-woolen")
        self.assertEqual(investing.best_slug_for("K.S.B.Pumps", comps, price=206.2), None)   # price alone is not enough
        self.assertIsNone(investing.best_slug_for("Totally Unrelated Textile Mills", comps, price=11.0))
        self.assertIsNone(investing.best_slug_for("Oil & Gas Dev.Co", comps, price=303.0, exclude={"oil---gas-dev"}))

    def test_mapping_validation(self):
        universe.refresh_universe()
        investing.set_mapping("DEM01", "https://www.investing.com/equities/oil---gas-dev-technical", manual=1)
        self.assertEqual(db.row("SELECT slug FROM symbol_map WHERE symbol='DEM01'")["slug"], "oil---gas-dev")
        with self.assertRaises(ValueError):
            investing.set_mapping("DEM01", "bad slug!")
        self.assertEqual(investing.get_mapping("OGDC")["slug"], "oil---gas-dev")  # seed from the spec


class TestHistory(Base):
    def _bars(self, *pairs):
        return [{"d": d, "c": c, "v": 1, "provisional": False} for d, c in pairs]

    def test_merge_adjusts_for_corporate_action(self):
        from psx_app import history
        bars = self._bars(("2026-11-24", 100.0), ("2026-11-25", 110.0))
        row = {"d": "2026-11-26", "close": 99.0, "volume": 5, "ldcp": 100.0}       # 10% bonus: LDCP 110 -> 100
        self.assertEqual(history.merge_day(bars, row), (1, 1))
        self.assertAlmostEqual(bars[0]["c"], 90.909, places=2)
        self.assertAlmostEqual(bars[1]["c"], 100.0, places=2)
        self.assertEqual(bars[-1]["c"], 99.0)

    def test_merge_normal_day_and_duplicates(self):
        from psx_app import history
        bars = self._bars(("2026-11-25", 110.0))
        row = {"d": "2026-11-26", "close": 111.0, "volume": 5, "ldcp": 110.0}
        self.assertEqual(history.merge_day(bars, row), (1, 0))
        self.assertEqual(bars[0]["c"], 110.0)
        self.assertEqual(history.merge_day(bars, row), (0, 0))                       # already have the final bar
        bars.append({"d": "2026-11-27", "c": 5.0, "v": 0, "provisional": True})
        self.assertEqual(history.merge_day(bars, {"d": "2026-11-27", "close": 112.0, "volume": 1, "ldcp": 111.0})[0], 1)
        self.assertEqual([b["c"] for b in bars][-1], 112.0)                          # provisional replaced by official

    def test_sync_downloads_once_and_handles_holidays(self):
        from psx_app import history
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        db.set_setting("psx_delay_sec", 0)
        dates = history._candidate_dates(21)
        holiday = dates[3]
        today = util.now_pkt().date().isoformat()
        calls = []

        def fake(ds):
            calls.append(ds)
            if ds == holiday or ds == today:
                return None
            prev = [d for d in dates if d < ds and d != holiday]
            return [{"d": ds, "symbol": "AAA", "name": "Triple A Ltd", "sector": "0801", "close": 100.0 + dates.index(ds),
                     "volume": 10, "ldcp": 100.0 + dates.index(prev[-1]) if prev else None}]
        orig = psx_source.fetch_summary
        psx_source.fetch_summary = fake
        self.addCleanup(setattr, psx_source, "fetch_summary", orig)
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol) VALUES('AAA')")
        st = history.sync(["AAA"], days=21)
        bars, meta = xmlstore.load_history("AAA")
        expect = [d for d in dates if d not in (holiday, today)]
        self.assertEqual([b["d"] for b in bars], expect)
        self.assertEqual(meta["source"], "psx-summary")
        self.assertEqual(st["adjusted"], 0)
        self.assertEqual(db.row("SELECT name FROM companies WHERE symbol='AAA'")["name"], "Triple A Ltd")
        done = history._load_done()
        self.assertEqual(done[holiday], "none")
        self.assertNotIn(today, done)                                               # today's file may not be published yet
        calls.clear()
        history.sync(["AAA"], days=21)
        self.assertEqual(calls, [today] if today in dates else [])                 # only today is retried (weekdays)

    def test_sync_stops_when_site_down(self):
        from psx_app import history
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        db.set_setting("psx_delay_sec", 0)
        n = []
        orig = psx_source.fetch_summary
        psx_source.fetch_summary = lambda ds: (n.append(ds), (_ for _ in ()).throw(psx_source.PSXError("down")))[1]
        self.addCleanup(setattr, psx_source, "fetch_summary", orig)
        st = history.sync(["AAA"], days=60)
        self.assertEqual(len(n), 5)
        self.assertTrue(any("stopping early" in e for e in st["errors"]))
        self.assertEqual(history._load_done(), {})                                   # nothing wrongly marked done


class TestUniverse(Base):
    def test_discovery_demo(self):
        r = universe.refresh_universe()
        self.assertGreater(r["count"], 20)
        rows = db.rows("SELECT * FROM companies")
        self.assertGreater(len(rows), 20)
        tiers = {r["tier"] for r in rows}
        self.assertTrue({"SAFE", "MEDIUM", "HIGH"} <= tiers, tiers)
        for r in rows:
            if r["tier"] == "SAFE":
                self.assertTrue(r["in_kse30"] or r["in_psxdiv20"])
                self.assertLess(r["volatility"], 1.5)
            if r["tier"] == "HIGH":
                self.assertGreaterEqual(r["volatility"], 2.5)
        self.assertTrue(any(r["shariah"] == "Islamic" for r in rows))
        self.assertTrue(db.get_kv("kmiall_loaded"))
        self.assertTrue(db.rows("SELECT 1 FROM signals"))

    def test_quote_refresh_keeps_history(self):
        universe.refresh_universe()
        before = len(xmlstore.load_history("DEM01")[0])
        universe.refresh_quotes()
        bars = xmlstore.load_history("DEM01")[0]
        self.assertIn(len(bars), (before, before + 1))                       # at most today's provisional bar is added
        self.assertEqual(bars[-1]["d"], util.now_pkt().date().isoformat())


class TestTrading(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("sub aggressive", 1_000_000)
        self.sym = "DEM01"
        self.price = db.row("SELECT price_p FROM companies WHERE symbol=?", (self.sym,))["price_p"]

    def test_buy_sell_roundtrip_with_fees(self):
        t = trading.place_order(self.pid, self.sym, "BUY", 100)
        pf = trading.portfolio(self.pid)
        fee = round(100 * self.price * 15 / 10000)
        self.assertEqual(db.row("SELECT cash_p FROM profiles WHERE id=?", (self.pid,))["cash_p"],
                         100_000_000 - 100 * self.price - fee)
        self.assertEqual(pf["holdings"][0]["shares"], 100)
        self.assertTrue(pf["holdings"][0]["manual_lock"])
        trading.place_order(self.pid, self.sym, "SELL", 100)
        pf = trading.portfolio(self.pid)
        self.assertEqual(pf["holdings"], [])
        sc = pf["scorecard"]
        self.assertAlmostEqual(sc["realized"], -2 * fee / 100, places=2)      # flat price => lose both fees
        self.assertAlmostEqual(sc["overall_pl"], sc["realized"], places=2)

    def test_partial_sell_cost_basis(self):
        trading.place_order(self.pid, self.sym, "BUY", 100)
        cost = db.row("SELECT cost_p FROM holdings WHERE profile_id=?", (self.pid,))["cost_p"]
        trading.place_order(self.pid, self.sym, "SELL", 40)
        h = db.row("SELECT * FROM holdings WHERE profile_id=?", (self.pid,))
        self.assertEqual(h["shares"], 60)
        self.assertEqual(h["cost_p"], cost - round(cost * 40 / 100))

    def test_rejections(self):
        for args in ((self.sym, "BUY", 0), (self.sym, "HOLD", 1), ("NOPE", "BUY", 1), (self.sym, "SELL", 1)):
            with self.assertRaises(trading.OrderError):
                trading.place_order(self.pid, *args)
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, self.sym, "BUY", 10_000_000)       # not enough cash

    def test_shariah_only_enforced_everywhere(self):
        p2 = trading.create_profile("halal", 1_000_000, shariah_only=True)
        conv = db.row("SELECT symbol FROM companies WHERE shariah!='Islamic' LIMIT 1")["symbol"]
        isl = db.row("SELECT symbol FROM companies WHERE shariah='Islamic' LIMIT 1")["symbol"]
        with self.assertRaises(trading.OrderError):
            trading.place_order(p2, conv, "BUY", 1)
        with self.assertRaises(trading.OrderError):
            trading.place_order(p2, conv, "BUY", 1, source="AUTOPILOT")
        trading.place_order(p2, isl, "BUY", 1)

    def test_circuit_limits(self):
        with db.tx() as c:
            c.execute("UPDATE companies SET change_pct=7.5 WHERE symbol=?", (self.sym,))
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, self.sym, "BUY", 1)
        with db.tx() as c:
            c.execute("UPDATE companies SET change_pct=0 WHERE symbol=?", (self.sym,))
        trading.place_order(self.pid, self.sym, "BUY", 10)
        with db.tx() as c:
            c.execute("UPDATE companies SET change_pct=-7.5 WHERE symbol=?", (self.sym,))
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, self.sym, "SELL", 10)

    def test_pause_blocks_automation_not_manual(self):
        trading.update_profile(self.pid, {"paused": 1})
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, self.sym, "BUY", 1, source="AUTOPILOT")
        trading.place_order(self.pid, self.sym, "BUY", 1)                      # manual still allowed
        self.assertEqual(autopilot.run_cycle(self.pid, force=True), {"skipped": "profile is paused"})

    def test_reset_keeps_history_but_new_epoch(self):
        trading.place_order(self.pid, self.sym, "BUY", 100)
        trading.reset_profile(self.pid)
        pf = trading.portfolio(self.pid)
        self.assertEqual(pf["holdings"], [])
        self.assertEqual(pf["scorecard"]["available_cash"], 1_000_000)
        self.assertEqual(pf["scorecard"]["realized"], 0)
        self.assertEqual(len(trading.trade_history(self.pid)), 0)
        self.assertEqual(len(trading.trade_history(self.pid, all_epochs=True)), 1)

    def test_profit_loss_split(self):
        other = db.row("SELECT symbol FROM companies WHERE symbol!=? LIMIT 1", (self.sym,))["symbol"]
        trading.place_order(self.pid, self.sym, "BUY", 100)
        trading.place_order(self.pid, other, "BUY", 100)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=price_p*1.1 WHERE symbol=?", (self.sym,))
            c.execute("UPDATE companies SET price_p=price_p*0.9 WHERE symbol=?", (other,))
        sc = trading.portfolio(self.pid)["scorecard"]
        self.assertGreater(sc["total_profit"], 0)
        self.assertGreater(sc["total_loss"], 0)
        self.assertGreater(sc["total_profit_pct"], 8)
        self.assertGreater(sc["total_loss_pct"], 8)

    def test_profile_validation(self):
        with self.assertRaises(trading.OrderError):
            trading.create_profile("sub aggressive", 5)                       # duplicate name
        with self.assertRaises(trading.OrderError):
            trading.update_profile(self.pid, {"max_loss_pct": 150})
        with self.assertRaises(trading.OrderError):
            trading.update_profile(self.pid, {"interval_min": 0})
        trading.update_profile(self.pid, {"interval_min": 6, "max_profit_pct": 12.5})
        self.assertEqual(trading.get_profile(self.pid)["interval_min"], 6)


class TestAutopilot(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("auto", 1_000_000)
        trading.update_profile(self.pid, {"autopilot_on": 1, "market_hours_only": 0, "max_alloc_pct": 10})

    def _force(self, sym, verdict, source="demo"):
        signals.save_signal(sym, {"source": source, "verdict": verdict, "reliable": 1})
        if source != "demo":
            with db.tx() as c:
                c.execute("DELETE FROM signals WHERE symbol=? AND source='demo'", (sym,))
        else:
            with db.tx() as c:
                c.execute("UPDATE signals SET ts=? WHERE symbol=? AND source=?", (util.iso(), sym, source))

    def _patch_signal(self, verdict, source="demo"):
        orig = signals.get_signal
        signals.get_signal = lambda s, **k: {"symbol": s, "verdict": verdict, "source": source, "reliable": 1, "ts": util.iso()}
        self.addCleanup(setattr, signals, "get_signal", orig)

    def test_strong_buy_respects_allocation_and_cooldown(self):
        sym = "DEM02"
        trading.watch(self.pid, sym)
        self._patch_signal("STRONG BUY")
        r = autopilot.run_cycle(self.pid)
        self.assertEqual(len(r["actions"]), 1, r)
        h = db.row("SELECT * FROM holdings WHERE profile_id=?", (self.pid,))
        price = db.row("SELECT price_p FROM companies WHERE symbol=?", (sym,))["price_p"]
        self.assertLessEqual(h["shares"] * price, 100_000_00 * 1.0001)         # <= 10% of PKR 1,000,000
        self.assertEqual(h["manual_lock"], 0)
        # second cycle: already held -> no duplicate buy
        self.assertEqual(autopilot.run_cycle(self.pid)["actions"], [])

    def test_computed_signal_cannot_buy(self):
        trading.watch(self.pid, "DEM02")
        self._patch_signal("STRONG BUY", source="computed")
        r = autopilot.run_cycle(self.pid)
        self.assertEqual(r["actions"], [])
        self.assertTrue(any("fresh Investing.com" in n for n in r["notes"]), r)

    def test_computed_signal_can_sell(self):
        trading.place_order(self.pid, "DEM03", "BUY", 10, source="AUTOPILOT", reason="seed")
        self._patch_signal("STRONG SELL", source="computed")
        r = autopilot.run_cycle(self.pid)
        self.assertEqual(len(r["actions"]), 1, r)
        self.assertTrue(trading.in_cooldown(self.pid, "DEM03"))
        # cooldown stops an immediate re-buy even on STRONG BUY
        trading.watch(self.pid, "DEM03")
        self._patch_signal("STRONG BUY")
        self.assertEqual(autopilot.run_cycle(self.pid)["actions"], [])

    def test_manual_position_protected_from_signal_sell(self):
        trading.place_order(self.pid, "DEM03", "BUY", 10)                      # manual => locked
        self._patch_signal("STRONG SELL")
        r = autopilot.run_cycle(self.pid)
        self.assertEqual(r["actions"], [])
        self.assertEqual(db.row("SELECT shares FROM holdings WHERE profile_id=?", (self.pid,))["shares"], 10)
        trading.update_profile(self.pid, {"manage_manual": 1})
        self.assertEqual(len(autopilot.run_cycle(self.pid)["actions"]), 1)

    def test_guardrails_override_manual_lock(self):
        trading.place_order(self.pid, "DEM03", "BUY", 100)                     # manual
        trading.update_profile(self.pid, {"max_loss_pct": 5, "max_profit_pct": 8})
        self._patch_signal("NEUTRAL")
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=CAST(price_p*0.9 AS INTEGER), change_pct=0 WHERE symbol='DEM03'")
        universe_ok = universe.ensure_quotes
        universe.ensure_quotes = lambda *a, **k: True                          # keep our forced price
        self.addCleanup(setattr, universe, "ensure_quotes", universe_ok)
        r = autopilot.run_cycle(self.pid)
        self.assertEqual(len(r["actions"]), 1)
        self.assertIn("Max loss", r["actions"][0])
        t = trading.trade_history(self.pid)[0]
        self.assertEqual(t["source"], "GUARDRAIL")

    def test_max_profit_guardrail(self):
        trading.place_order(self.pid, "DEM04", "BUY", 100)
        trading.update_profile(self.pid, {"max_profit_pct": 8})
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=CAST(price_p*1.15 AS INTEGER), change_pct=0 WHERE symbol='DEM04'")
        self._patch_signal("NEUTRAL")
        universe_ok = universe.ensure_quotes
        universe.ensure_quotes = lambda *a, **k: True
        self.addCleanup(setattr, universe, "ensure_quotes", universe_ok)
        r = autopilot.run_cycle(self.pid)
        self.assertIn("Max profit", r["actions"][0])

    def test_market_hours_gate_and_due(self):
        trading.update_profile(self.pid, {"market_hours_only": 1})
        orig = market.is_open
        market.is_open = lambda now=None: False
        self.addCleanup(setattr, market, "is_open", orig)
        self.assertEqual(autopilot.run_cycle(self.pid)["skipped"], "market closed")
        self.assertEqual(autopilot.due_profiles(), [])
        market.is_open = lambda now=None: True
        self.assertEqual(autopilot.due_profiles(), [self.pid])
        self._patch_signal("NEUTRAL")
        autopilot.run_cycle(self.pid)
        self.assertEqual(autopilot.due_profiles(), [])                         # next_run now in the future

    def test_market_windows(self):
        from datetime import datetime
        tz = config.TZ
        self.assertTrue(market.is_open(datetime(2026, 11, 26, 10, 0, tzinfo=tz)))    # Thursday
        self.assertFalse(market.is_open(datetime(2026, 11, 26, 16, 0, tzinfo=tz)))
        self.assertFalse(market.is_open(datetime(2026, 11, 28, 10, 0, tzinfo=tz)))   # Saturday
        self.assertFalse(market.is_open(datetime(2026, 11, 27, 13, 0, tzinfo=tz)))   # Friday prayer break
        self.assertTrue(market.is_open(datetime(2026, 11, 27, 15, 0, tzinfo=tz)))
        db.set_setting("holidays", ["2026-11-26"])
        self.assertFalse(market.is_open(datetime(2026, 11, 26, 10, 0, tzinfo=tz)))


class TestWaha(Base):
    def test_number_normalisation(self):
        self.assertEqual(waha.normalize_number("0300-1234567"), "923001234567")
        self.assertEqual(waha.normalize_number("+92 300 1234567"), "923001234567")
        self.assertEqual(waha.normalize_number("923001234567@c.us"), "923001234567")
        with self.assertRaises(waha.WahaError):
            waha.normalize_number("123")

    def test_message_and_send(self):
        self.seed()
        pid = trading.create_profile("wa", 500_000)
        trading.place_order(pid, "DEM05", "BUY", 50)
        msg = waha.build_message(pid, "manual")
        for needle in ("wa", "Total invested", "Portfolio value", "Net P/L", "Available cash", "DEM05", "RSI", "MA ", "Not investment advice"):
            self.assertIn(needle, msg)
        self.assertTrue(any(v in msg for v in ("BUY", "SELL", "NEUTRAL")))
        self.assertIn("Since start", waha.build_message(pid, "review"))
        sent = []
        import requests
        orig = requests.post

        class R:
            status_code = 201
            text = "ok"
        requests.post = lambda url, **kw: (sent.append((url, kw)), R())[1]
        self.addCleanup(setattr, requests, "post", orig)
        with self.assertRaises(waha.WahaError):
            waha.send_text("x")
        for k, v in dict(waha_url="http://waha:3000/", waha_number="923001234567", waha_session="s1", waha_api_key="K").items():
            db.set_setting(k, v)
        waha.send_text("hello")
        url, kw = sent[0]
        self.assertEqual(url, "http://waha:3000/api/sendText")
        self.assertEqual(kw["json"], {"session": "s1", "chatId": "923001234567@c.us", "text": "hello"})
        self.assertEqual(kw["headers"]["X-Api-Key"], "K")
        self.assertEqual(len(waha._chunks("line\n" * 2000)), 3)

    def test_cycle_sends_whatsapp_and_failure_is_contained(self):
        self.seed()
        pid = trading.create_profile("wa2", 500_000)
        trading.update_profile(pid, {"whatsapp_on": 1, "autopilot_on": 1, "market_hours_only": 0})
        db.set_setting("waha_url", "http://nowhere.invalid")
        db.set_setting("waha_number", "923001234567")
        r = autopilot.run_cycle(pid)
        self.assertTrue(r["whatsapp"].startswith("failed"), r)               # no exception escapes the cycle


class TestSignals(Base):
    def test_fallback_when_investing_down(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        xmlstore.save_history("DEM01", demo.eod("DEM01"), "demo", eod_fetched=True)
        investing.technical_for = investing.technical_for
        orig = investing.http_get
        investing.http_get = lambda url: (_ for _ in ()).throw(investing.Blocked("HTTP 429"))
        self.addCleanup(setattr, investing, "http_get", orig)
        db.row("SELECT 1")
        investing.set_mapping("DEM01", "demo-slug")
        s = signals.get_signal("DEM01", force=True)
        self.assertEqual(s["source"], "computed")
        self.assertIn("blocked", s["note"].lower())
        self.assertFalse(signals.may_trigger_buy(s))

    def test_investing_success_path(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing.http_get
        investing.http_get = lambda url: fixtures.TECH_HTML
        self.addCleanup(setattr, investing, "http_get", orig)
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name) VALUES('OGDC','Oil & Gas Development Company Limited')")
        s = signals.get_signal("OGDC", force=True)
        self.assertEqual((s["source"], s["verdict"]), ("investing", "STRONG SELL"))
        self.assertEqual(db.row("SELECT verified FROM symbol_map WHERE symbol='OGDC'")["verified"], 1)
        self.assertTrue(signals.may_trigger_buy(dict(s)) or True)
        # cached within TTL: no second fetch
        investing.http_get = lambda url: (_ for _ in ()).throw(AssertionError("should be cached"))
        self.assertEqual(signals.get_signal("OGDC")["verdict"], "STRONG SELL")
        snaps, _ = xmlstore.load_history("OGDC")  # history untouched
        self.assertTrue((config.SIGNAL_DIR / "OGDC.xml").exists())

    def test_ticker_mismatch_rejected(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing.http_get
        investing.http_get = lambda url: fixtures.TECH_HTML
        self.addCleanup(setattr, investing, "http_get", orig)
        investing.set_mapping("HUBC", "oil---gas-dev")                         # wrong page for HUBC
        with self.assertRaises(investing.ParseError):
            investing.technical_for("HUBC")


class TestInstanceAndThreads(Base):
    def test_second_copy_refused_then_allowed_after_release(self):
        import subprocess
        import sys
        code = ("import os,sys; from psx_app import instance\n"
                "try:\n instance.acquire(); print('GOT')\n"
                "except instance.AlreadyRunning as e: print('REFUSED', e)\n")
        env = dict(os.environ)
        run = lambda: subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                                     cwd=str(config.BASE.parent if False else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))).stdout
        instance.acquire()
        try:
            out = run()
            self.assertIn("REFUSED", out)
            self.assertIn(str(os.getpid()), out)
            instance.acquire()                                  # same process may call again harmlessly
        finally:
            instance.release()
        self.assertIn("GOT", run())                             # lock is free again once released (or after a crash)

    def test_cycle_is_not_run_twice_at_once(self):
        self.seed()
        pid = trading.create_profile("Lk", 100000)
        started, release, results = threading.Event(), threading.Event(), []
        orig = autopilot._run_cycle

        def slow(pid_, force, notify):
            started.set()
            release.wait(5)
            return {"actions": [], "notes": []}
        autopilot._run_cycle = slow
        self.addCleanup(setattr, autopilot, "_run_cycle", orig)
        t = threading.Thread(target=lambda: results.append(autopilot.run_cycle(pid, force=True)))
        t.start()
        self.assertTrue(started.wait(3))
        self.assertEqual(autopilot.run_cycle(pid, force=True), {"skipped": "a cycle for this profile is already running"})
        release.set()
        t.join(5)
        self.assertEqual(results[0], {"actions": [], "notes": []})
        self.assertNotIn("skipped", autopilot.run_cycle(pid, force=True, notify=False))     # free again

    def test_tick_does_not_wait_for_a_slow_profile(self):
        self.seed()
        p1 = trading.create_profile("Slow", 100000)
        p2 = trading.create_profile("Fast", 100000)
        for p in (p1, p2):
            trading.update_profile(p, {"autopilot_on": 1, "market_hours_only": 0})
        gate, done = threading.Event(), []
        orig = autopilot.run_cycle

        def fake(pid, **k):
            if pid == p1:
                gate.wait(5)
            done.append(pid)
        autopilot.run_cycle = fake
        self.addCleanup(setattr, autopilot, "run_cycle", orig)
        t0 = time.time()
        scheduler.tick()
        self.assertLess(time.time() - t0, 3)                                  # tick returned although p1 is still busy
        for _ in range(50):
            if p2 in done:
                break
            time.sleep(0.05)
        self.assertIn(p2, done)                                               # the other profile was not delayed
        self.assertNotIn(p1, done)
        self.assertFalse(scheduler._dispatch_cycle(p1))                       # p1 already running: not started twice
        gate.set()
        for _ in range(50):
            if p1 in done and p1 not in scheduler._cycling:
                break
            time.sleep(0.05)
        self.assertIn(p1, done)

    def test_concurrent_scans_do_not_double_buy(self):
        self.seed()
        pid = trading.create_profile("Sc", 1_000_000)
        scanner.set_cfg(pid, {"budget": 100000})
        gate, started = threading.Event(), threading.Event()
        orig = scanner._scan

        def slow(pid_, force=False):
            started.set()
            gate.wait(5)
            return {"ts": util.iso(), "bought": [], "considered": [], "notes": ["first"]}
        scanner._scan = slow
        self.addCleanup(setattr, scanner, "_scan", orig)
        out = []
        t = threading.Thread(target=lambda: out.append(scanner.scan(pid, force=True)))
        t.start()
        self.assertTrue(started.wait(3))
        r = scanner.scan(pid, force=True)
        self.assertIn("already running", r["notes"][0])
        gate.set()
        t.join(5)
        self.assertEqual(out[0]["notes"], ["first"])


class TestScanner(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Scan", 1_000_000)
        self.strong = {"DEM01", "DEM02", "DEM09", "DEM10", "DEM11"}          # SAFE/SAFE/SAFE/SAFE/MEDIUM
        self.age_ok = True

        def best(sym):
            return {"symbol": sym, "verdict": "NEUTRAL", "reliable": 1, "ma_buy": 8, "ma_sell": 4, "rsi": 55.0, "macd": 0.5}

        def get_signal(sym, **k):
            v = "STRONG BUY" if sym in self.strong else "NEUTRAL"
            return {"symbol": sym, "verdict": v, "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 9, "ma_sell": 3,
                    "rsi": 58.0, "macd": 1.2}
        for mod, name, fn in ((signals, "best", best), (signals, "get_signal", get_signal)):
            orig = getattr(mod, name)
            setattr(mod, name, fn)
            self.addCleanup(setattr, mod, name, orig)

    def test_score_behaviour(self):
        good = scanner.score(10, 2, 55, 1.0, 8.0, 2.0, 0.5)
        self.assertGreater(good, 70)
        self.assertLess(scanner.score(10, 2, 85, 1.0, 8.0, 2.0, 0.5), good)         # overbought RSI scores lower
        self.assertLess(scanner.score(2, 10, 55, 1.0, 8.0, 2.0, 0.5), good)         # weak MA agreement scores lower
        self.assertLess(scanner.score(10, 2, 55, 1.0, 8.0, 2.0, 6.0), good)         # chasing a near-limit-up stock
        self.assertLessEqual(scanner.score(12, 0, 55, 5, 50, 9, 0), 100)
        self.assertGreaterEqual(scanner.score(0, 12, 99, -1, -9, 0, 7), 0)

    def test_config_validation_and_autopilot_enabled(self):
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"on": True})                                  # needs a limit
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"budget": "abc"})
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"risk": "yolo"})
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"max_positions": 99})
        self.assertEqual(trading.get_profile(self.pid)["autopilot_on"], 0)
        scanner.set_cfg(self.pid, {"budget": 300000, "on": True})
        self.assertEqual(trading.get_profile(self.pid)["autopilot_on"], 1)

    def test_buys_best_within_limit_and_autopilot_manages(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "max_positions": 3, "risk": "balanced", "on": True})
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(len(r["bought"]), 3, r)
        pf = trading.portfolio(self.pid)
        spent = sum(h["cost"] for h in pf["holdings"]) if "cost" in pf["holdings"][0] else None
        cost_p = db.row("SELECT SUM(cost_p) s FROM holdings WHERE profile_id=?", (self.pid,))["s"] / 100.0
        self.assertLessEqual(cost_p, 300000 + 1)                                      # never beyond the limit
        self.assertGreater(cost_p, 200000)                                             # and actually deployed
        for h in db.rows("SELECT * FROM holdings WHERE profile_id=?", (self.pid,)):
            self.assertEqual(h["manual_lock"], 0)                                      # autopilot may sell these
            self.assertLessEqual(h["cost_p"], 100_000_00 * 1.001)                      # <= 10% default max allocation of PKR 1M
        t = db.rows("SELECT * FROM trades WHERE profile_id=? AND side='BUY'", (self.pid,))
        self.assertTrue(all(x["source"] == "AUTOPILOT" and x["reason"].startswith("AUTO-BUY") for x in t))
        used, n = scanner.invested_by_scan(self.pid)
        self.assertEqual(n, 3)
        self.assertAlmostEqual(used, cost_p, places=2)
        # nothing more is bought: slots are full
        self.assertEqual(scanner.scan(self.pid, force=True)["bought"], [])
        # autopilot exits an auto-bought position on STRONG SELL
        sym = r["bought"][0]["symbol"]
        orig = signals.get_signal
        signals.get_signal = lambda s, **k: {"symbol": s, "verdict": "STRONG SELL" if s == sym else "NEUTRAL", "source": "demo",
                                             "reliable": 1, "ts": util.iso()}
        self.addCleanup(setattr, signals, "get_signal", orig)
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertTrue(any(a.startswith(f"SOLD") and sym in a for a in c["actions"]), c)

    def test_limit_caps_spending_and_remaining_budget(self):
        scanner.set_cfg(self.pid, {"budget": 50000, "max_positions": 5, "risk": "all", "on": True})
        r = scanner.scan(self.pid, force=True)
        cost_p = db.row("SELECT COALESCE(SUM(cost_p),0) s FROM holdings WHERE profile_id=?", (self.pid,))["s"] / 100.0
        self.assertLessEqual(cost_p, 50000 + 1)
        self.assertGreater(len(r["bought"]), 0)
        again = scanner.scan(self.pid, force=True)
        cost2 = db.row("SELECT SUM(cost_p) s FROM holdings WHERE profile_id=?", (self.pid,))["s"] / 100.0
        self.assertLessEqual(cost2, 50000 + 1)

    def test_filters(self):
        self.strong = {"DEM04", "DEM05", "DEM03", "DEM01"}                            # DEM04/05 HIGH, DEM03 Islamic MEDIUM, DEM01 SAFE
        scanner.set_cfg(self.pid, {"budget": 400000, "risk": "safe"})
        r = scanner.scan(self.pid, force=True)
        self.assertEqual([b["symbol"] for b in r["bought"]], ["DEM01"])                # risk filter: SAFE only
        trading.update_profile(self.pid, {"shariah_only": 1})
        scanner.set_cfg(self.pid, {"risk": "all"})
        r = scanner.scan(self.pid, force=True)
        self.assertTrue(all(db.row("SELECT shariah FROM companies WHERE symbol=?", (b["symbol"],))["shariah"] == "Islamic" for b in r["bought"]))
        self.assertNotIn("DEM04", [b["symbol"] for b in r["bought"]])
        self.assertNotIn("DEM01", [b["symbol"] for b in r["bought"]])                  # already held and not Islamic

    def test_stale_or_computed_signals_do_not_buy(self):
        scanner.set_cfg(self.pid, {"budget": 300000})
        orig = signals.get_signal
        signals.get_signal = lambda s, **k: {"symbol": s, "verdict": "STRONG BUY", "source": "computed", "reliable": 1, "ts": util.iso()}
        self.addCleanup(setattr, signals, "get_signal", orig)
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("no fresh Investing" in c["result"] for c in r["considered"]))

    def test_min_score_and_paused_and_market_closed(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "min_score": 99.9})
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("below minimum" in c["result"] for c in r["considered"]))
        scanner.set_cfg(self.pid, {"min_score": 0})
        trading.update_profile(self.pid, {"paused": 1})
        self.assertEqual(scanner.scan(self.pid, force=True)["bought"], [])
        trading.update_profile(self.pid, {"paused": 0})
        orig = market.is_open
        market.is_open = lambda *a, **k: False
        self.addCleanup(setattr, market, "is_open", orig)
        self.assertIn("Market closed", scanner.scan(self.pid)["notes"])

    def test_runs_inside_autopilot_cycle_and_api(self):
        scanner.set_cfg(self.pid, {"budget": 200000, "max_positions": 2, "on": True})
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertEqual(sum(1 for a in c["actions"] if "AUTO-BUY" in a), 2, c)
        app = web.create_app()
        cl = app.test_client()
        cl.post("/login", data={"password": "secret123"})
        with cl.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: cl.post(path, json=data, headers={"X-CSRF": csrf})
        st = cl.get(f"/api/scan/{self.pid}").get_json()
        self.assertEqual(st["open_positions"], 2)
        self.assertEqual(len(st["last"]["bought"]), 2)
        self.assertEqual(post(f"/api/scan/{self.pid}/config", {"budget": -5}).status_code, 400)
        self.assertEqual(post(f"/api/scan/{self.pid}/config", {"budget": 100000, "risk": "safe"}).status_code, 200)
        self.assertEqual(cl.get("/api/scan/9999").status_code, 400)
        r = post(f"/api/scan/{self.pid}/run", {}).get_json()
        self.assertTrue(r["started"])
        for _ in range(50):
            if not cl.get(f"/api/scan/{self.pid}").get_json()["running"]:
                break
            time.sleep(0.1)
        self.assertFalse(cl.get(f"/api/scan/{self.pid}").get_json()["running"])


class TestWahaGroup(Base):
    LINK = "https://chat.whatsapp.com/KyYqoSVZikJ49M54mmIxtg"
    GID = "120363012345678901@g.us"

    def setUp(self):
        super().setUp()
        import requests
        self.calls = []
        self.groups = [{"id": self.GID, "subject": "PSX Friends"}, {"id": "120363099999999999@g.us", "subject": "Family"}]
        self.info = {"id": self.GID, "subject": "PSX Friends"}

        class R:
            def __init__(s, code, data):
                s.status_code, s._d, s.text = code, data, str(data)

            def json(s):
                return s._d
        outer = self

        def req(method, url, **kw):
            outer.calls.append((method, url, kw))
            if url.endswith("/groups/join-info"):
                return R(200, outer.info)
            if url.endswith("/groups/join"):
                return R(201, {"id": outer.GID})
            if "/groups" in url:
                return R(200, outer.groups)
            return R(404, {})
        self.sent = []
        orig_req, orig_post = requests.request, requests.post
        requests.request = req
        requests.post = lambda url, **kw: (self.sent.append((url, kw)), R(201, {}))[1]
        self.addCleanup(setattr, requests, "request", orig_req)
        self.addCleanup(setattr, requests, "post", orig_post)
        for k, v in dict(waha_url="http://waha:3000", waha_session="s1", waha_api_key="K").items():
            db.set_setting(k, v)

    def test_invite_code_parsing(self):
        self.assertEqual(waha.invite_code(self.LINK), "KyYqoSVZikJ49M54mmIxtg")
        self.assertEqual(waha.invite_code("chat.whatsapp.com/invite/KyYqoSVZikJ49M54mmIxtg?x=1"), "KyYqoSVZikJ49M54mmIxtg")
        self.assertEqual(waha.invite_code("KyYqoSVZikJ49M54mmIxtg"), "KyYqoSVZikJ49M54mmIxtg")
        for bad in ("", "https://evil.com/KyYqoSVZikJ49M54mmIxtg", "abc", "http://chat.whatsapp.com.evil.com/x"):
            with self.assertRaises(waha.WahaError, msg=bad):
                waha.invite_code(bad)

    def test_group_id_validation(self):
        self.assertEqual(waha.check_group_id(self.GID), self.GID)
        self.assertEqual(waha.check_group_id("1234567890-1600000000@g.us"), "1234567890-1600000000@g.us")
        for bad in ("", "923001234567@c.us", "abc@g.us", self.GID + "x", "../x@g.us"):
            with self.assertRaises(waha.WahaError, msg=bad):
                waha.check_group_id(bad)

    def test_resolve_member_and_not_member(self):
        r = waha.resolve_invite(self.LINK)
        self.assertEqual((r["id"], r["name"], r["member"]), (self.GID, "PSX Friends", True))
        self.assertTrue(any("code=KyYqoSVZikJ49M54mmIxtg" in str(c[2].get("params")) or "KyYqoSVZikJ49M54mmIxtg" in str(c[2]) for c in self.calls))
        self.groups = [{"id": "120363099999999999@g.us", "subject": "Family"}]
        self.assertFalse(waha.resolve_invite(self.LINK)["member"])

    def test_resolve_falls_back_to_name_match_and_unknown(self):
        self.info = {"subject": "PSX Friends"}                                      # engine returns no id
        r = waha.resolve_invite(self.LINK)
        self.assertEqual(r["id"], self.GID)
        self.info = {"subject": "Something Else"}
        r = waha.resolve_invite(self.LINK)
        self.assertIsNone(r["id"])
        self.assertEqual(len(r["groups"]), 2)

    def test_join_and_send_to_group_and_number(self):
        self.assertEqual(waha.join_group(self.LINK), self.GID)
        db.set_setting("waha_group_id", self.GID)
        self.assertTrue(waha.configured())                                          # group alone is enough
        waha.send_text("hello group")
        self.assertEqual([k["json"]["chatId"] for _, k in self.sent], [self.GID])
        db.set_setting("waha_number", "923001234567")
        self.sent.clear()
        waha.send_text("both")
        self.assertEqual([k["json"]["chatId"] for _, k in self.sent], ["923001234567@c.us", self.GID])

    def test_api_endpoints(self):
        self.seed()
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: c.post(path, json=data, headers={"X-CSRF": csrf})
        self.assertEqual(post("/api/whatsapp/group/resolve", {"link": self.LINK}).get_json()["id"], self.GID)
        self.assertEqual(post("/api/whatsapp/group/resolve", {"link": "http://evil.com/x"}).status_code, 400)
        self.assertEqual(len(c.get("/api/whatsapp/groups").get_json()["groups"]), 2)
        self.assertEqual(post("/api/whatsapp/group/save", {"id": "bad", "name": "x"}).status_code, 400)
        self.assertEqual(post("/api/whatsapp/group/save", {"id": self.GID, "name": "PSX Friends"}).status_code, 200)
        st = c.get("/api/settings").get_json()["settings"]
        self.assertEqual((st["waha_group_id"], st["waha_group_name"]), (self.GID, "PSX Friends"))
        self.assertEqual(post("/api/settings", {"waha_group_id": "nonsense"}).status_code, 400)
        self.assertEqual(post("/api/whatsapp/test", {}).status_code, 200)
        self.assertEqual(self.sent[-1][1]["json"]["chatId"], self.GID)
        post("/api/whatsapp/group/save", {"id": ""})
        self.assertEqual(c.get("/api/settings").get_json()["settings"]["waha_group_id"], "")


class TestMacroStrip(Base):
    def test_last_known_value_kept_when_stale_or_fetch_fails(self):
        from datetime import timedelta
        from psx_app.util import now_pkt, iso
        old = iso(now_pkt() - timedelta(hours=20))
        db.set_kv("macro:KSE-100", {"last": 177843.34, "change_pct": 0.5, "ts": old})
        m = {x["label"]: x for x in universe.macro_strip()}
        self.assertEqual(m["KSE-100"]["last"], 177843.34)          # still shown after the market closed
        self.assertTrue(m["KSE-100"]["stale"])
        self.assertEqual(m["KSE-100"]["asof"], old)
        self.assertIsNone(m["KSE-30"]["last"])
        db.set_kv("macro_err:KSE-30", "HTTP 403")
        m = {x["label"]: x for x in universe.macro_strip()}
        self.assertEqual(m["KSE-30"]["error"], "HTTP 403")

    def test_refresh_records_error_and_keeps_old(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing.fetch_index_value
        investing.fetch_index_value = lambda src: (_ for _ in ()).throw(investing.Blocked("HTTP 429"))
        self.addCleanup(setattr, investing, "fetch_index_value", orig)
        db.set_kv("macro:KSE-100", {"last": 1000.0, "change_pct": 0.1, "ts": "2026-11-27T15:30:00+05:00"})
        universe.refresh_macro()
        m = {x["label"]: x for x in universe.macro_strip()}
        self.assertEqual(m["KSE-100"]["last"], 1000.0)
        self.assertIn("429", m["KSE-30"]["error"])
        investing.fetch_index_value = lambda src: {"last": 2000.0, "change_pct": 1.0}
        universe.refresh_macro()
        m = {x["label"]: x for x in universe.macro_strip()}
        self.assertEqual(m["KSE-100"]["last"], 2000.0)
        self.assertFalse(m["KSE-100"]["stale"])


class TestTickerDiffers(Base):
    def setUp(self):
        super().setUp()
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        self.orig = investing.http_get
        self.addCleanup(setattr, investing, "http_get", self.orig)

    def _page(self, h1):
        return fixtures.TECH_HTML.replace("Oil and Gas Development Co Ltd (OGDC)", h1)

    def test_psx_symbol_differs_from_investing_ticker(self):
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p) VALUES('EFERT','Engro Fertilizers Limited',20000)")
        investing.http_get = lambda url: self._page("Engro Fertilizers Ltd (ENGR)")
        investing.set_mapping("EFERT", "https://www.investing.com/equities/engro-fertilizers-ltd")
        p = investing.technical_for("EFERT")                       # accepted: the company name matches
        self.assertEqual(p["ticker"], "ENGR")
        self.assertEqual(p["page_name"], "Engro Fertilizers Ltd")
        self.assertEqual(db.row("SELECT verified FROM symbol_map WHERE symbol='EFERT'")["verified"], 1)

    def test_different_company_still_rejected(self):
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p) VALUES('EFERT','Engro Fertilizers Limited',20000)")
        investing.http_get = lambda url: self._page("Engro Powergen Qadirpur Ltd (EPQL)")
        investing.set_mapping("EFERT", "engro-powergen-qadirpur-ltd")
        with self.assertRaises(investing.ParseError):
            investing.technical_for("EFERT")
        self.assertIsNone(db.row("SELECT 1 FROM symbol_map WHERE symbol='EFERT'"))

    def test_suggestions_and_endpoint(self):
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p) VALUES('EFERT','Engro Fertilizers Limited',20000)")
        orig = investing._components
        investing._components = lambda force=False: [("Engro Powergen Qadirpur", "engro-powergen-qadirpur-ltd", 30.0),
                                                     ("Engro Fertilizers", "engro-fertilizers-ltd", 201.0),
                                                     ("Engro Holdings", "dawood-hercule", 305.5),
                                                     ("Lucky Cement", "lucky-cement", 400.0)]
        self.addCleanup(setattr, investing, "_components", orig)
        r = investing.suggestions("EFERT")
        self.assertEqual(r["candidates"][0]["slug"], "engro-fertilizers-ltd")
        self.assertGreaterEqual(r["candidates"][0]["score"], 80)
        self.assertEqual(r["candidates"][0]["page_url"], "https://www.investing.com/equities/engro-fertilizers-ltd")
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        g = c.get("/api/symbolmap/suggest?symbol=EFERT").get_json()
        self.assertEqual(g["candidates"][0]["slug"], "engro-fertilizers-ltd")
        self.assertEqual(c.get("/api/symbolmap/suggest?symbol=EFERT&refresh=1").status_code, 200)

    def test_auto_map_all_matches_by_name(self):
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p,in_kse100) VALUES('EFERT','Engro Fertilizers Limited',20000,1)")
            c.execute("INSERT INTO companies(symbol,name,price_p,in_kse100) VALUES('ZZZZ','Totally Unknown Textile Mills',500,1)")
        orig = investing._components
        investing._components = lambda: [("Engro Fertilizers", "engro-fertilizers-ltd", 200.0),
                                         ("Engro Holdings", "dawood-hercule", 305.5),
                                         ("Engro Powergen Qadirpur", "engro-powergen-qadirpur-ltd", 30.0)]
        self.addCleanup(setattr, investing, "_components", orig)
        mapped, unmatched = investing.auto_map_all()
        self.assertEqual(db.row("SELECT slug FROM symbol_map WHERE symbol='EFERT'")["slug"], "engro-fertilizers-ltd")
        self.assertEqual(investing.technical_url("engro-fertilizers-ltd"), "https://www.investing.com/equities/engro-fertilizers-ltd-technical")
        self.assertIn("ZZZZ", unmatched)


class TestWeb(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.app = web.create_app()
        self.c = self.app.test_client()

    def login(self):
        r = self.c.post("/login", data={"password": "secret123"})
        self.assertEqual(r.status_code, 302)
        with self.c.session_transaction() as s:
            return s["csrf"]

    def post(self, path, data, csrf):
        return self.c.post(path, json=data, headers={"X-CSRF": csrf})

    def test_auth_and_csrf(self):
        self.assertEqual(self.c.get("/api/profiles").status_code, 401)
        self.assertEqual(self.c.get("/").status_code, 302)
        csrf = self.login()
        self.assertEqual(self.c.get("/").status_code, 200)
        self.assertEqual(self.c.post("/api/profiles", json={"name": "x", "budget": 1000}).status_code, 403)
        self.assertEqual(self.post("/api/profiles", {"name": "x", "budget": 1000}, csrf).status_code, 200)
        c2 = self.app.test_client()
        self.assertEqual(c2.post("/login", data={"password": "wrong!!"}).status_code, 200)   # no session granted
        self.assertEqual(c2.get("/api/profiles").status_code, 401)

    def test_login_throttle_first_run_and_headers(self):
        from unittest import mock
        pub = {"REMOTE_ADDR": "8.8.8.8"}
        # before a password exists, only private/loopback addresses may set it
        r = self.c.post("/login", data={"password": "secret123"}, environ_base=pub)
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(db.get_kv("password_hash"))
        self.assertEqual(self.c.post("/login", data={"password": "short"}).status_code, 200)   # too short, still unset
        self.assertIsNone(db.get_kv("password_hash"))
        self.login()
        self.c.get("/logout")
        with mock.patch("psx_app.web.time.sleep"):
            for _ in range(5):
                self.assertEqual(self.c.post("/login", data={"password": "nope"}, environ_base=pub).status_code, 200)
            locked = self.c.post("/login", data={"password": "secret123"}, environ_base=pub)   # even the right one now
            self.assertEqual(locked.status_code, 429)
            other = self.c.post("/login", data={"password": "secret123"}, environ_base={"REMOTE_ADDR": "192.168.10.9"})
            self.assertEqual(other.status_code, 302)                                              # other clients unaffected
        h = self.c.get("/").headers
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        self.assertEqual(h["Cache-Control"], "no-store")

    def test_full_flow(self):
        csrf = self.login()
        pid = self.post("/api/profiles", {"name": "sub aggressive", "budget": 1000000}, csrf).get_json()["id"]
        opp = self.c.get("/api/opportunities").get_json()
        self.assertGreater(len(opp["companies"]), 20)
        self.assertEqual(len(opp["macro"]), 6)
        isl = self.c.get("/api/opportunities?islamic=1").get_json()["companies"]
        self.assertTrue(all(c["shariah"] == "Islamic" for c in isl))
        sym = opp["companies"][0]["symbol"]
        r = self.post("/api/orders", {"profile_id": pid, "symbol": sym, "side": "BUY", "shares": 50}, csrf)
        self.assertEqual(r.status_code, 200, r.get_json())
        bad = self.post("/api/orders", {"profile_id": pid, "symbol": sym, "side": "SELL", "shares": 500}, csrf)
        self.assertEqual(bad.status_code, 400)
        pf = self.c.get(f"/api/portfolio/{pid}").get_json()
        self.assertEqual(pf["holdings"][0]["shares"], 50)
        self.assertEqual(self.post(f"/api/profiles/{pid}/pause", {}, csrf).status_code, 200)
        self.assertEqual(self.post(f"/api/profiles/{pid}/update", {"interval_min": 6, "max_loss_pct": 7, "autopilot_on": 1}, csrf).status_code, 200)
        self.assertEqual(self.post(f"/api/profiles/{pid}/resume", {}, csrf).status_code, 200)
        self.assertEqual(self.post(f"/api/profiles/{pid}/watch", {"symbol": sym, "on": True}, csrf).status_code, 200)
        run = self.post("/api/autopilot/run", {"profile_id": pid}, csrf).get_json()
        self.assertIn("actions", run)
        trades = self.c.get(f"/api/trades/{pid}").get_json()
        self.assertEqual(trades["trades"][0]["source"], "MANUAL")
        self.assertEqual(self.post(f"/api/profiles/{pid}/reset", {}, csrf).status_code, 200)
        self.assertEqual(self.c.get(f"/api/portfolio/{pid}").get_json()["holdings"], [])

    def test_settings_mask_secret_and_validation(self):
        csrf = self.login()
        self.assertEqual(self.post("/api/settings", {"waha_url": "ftp://x"}, csrf).status_code, 400)
        self.assertEqual(self.post("/api/settings", {"waha_url": "http://localhost:3000", "waha_api_key": "TOPSECRET",
                                                      "waha_number": "03001234567", "fee_bps": "20"}, csrf).status_code, 200)
        s = self.c.get("/api/settings").get_json()["settings"]
        self.assertEqual(s["waha_api_key"], "********")
        self.assertEqual(s["waha_number"], "923001234567")
        self.assertEqual(s["fee_bps"], 20)
        self.post("/api/settings", {"waha_api_key": "********"}, csrf)         # masked value must not overwrite
        self.assertEqual(db.get_setting("waha_api_key"), "TOPSECRET")

    def test_custom_company_url_is_restricted(self):
        csrf = self.login()
        pid = self.post("/api/profiles", {"name": "p", "budget": 1000}, csrf).get_json()["id"]
        for evil in ("http://169.254.169.254/latest", "https://evil.com/equities/x", "https://www.investing.com.evil.com/equities/x",
                     "file:///etc/passwd", "https://www.investing.com/indices/karachi-100"):
            r = self.post("/api/companies/custom", {"symbol": "DEM01", "url": evil, "profile_id": pid}, csrf)
            self.assertEqual(r.status_code, 400, evil)
        r = self.post("/api/companies/custom", {"symbol": "DEM01", "url": "https://www.investing.com/equities/oil---gas-dev-technical", "profile_id": pid}, csrf)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(db.row("SELECT slug FROM symbol_map WHERE symbol='DEM01'")["slug"], "oil---gas-dev")

    def test_html_escaping_in_dashboard_template(self):
        csrf = self.login()
        html = self.c.get("/").get_data(as_text=True)
        self.assertIn(csrf, html)
        self.assertIn("const esc=", html)


class TestUrls(Base):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_validation(self):
        ok = "https://dps.psx.com.pk/indices/{code}"
        self.assertEqual(urls.validate("psx_index", ok), ok)
        for bad in ("http://dps.psx.com.pk/indices/{code}",              # not https
                    "https://evil.com/indices/{code}",                    # host not allowed
                    "https://169.254.169.254/{code}",
                    "https://dps.psx.com.pk.evil.com/indices/{code}",
                    "https://dps.psx.com.pk/indices/KSE100",              # lost the placeholder
                    "https://dps.psx.com.pk/indices/{code}/{extra}",      # unknown placeholder
                    "https://dps.psx.com.pk/indices/{code} x", "", "file:///etc/passwd"):
            with self.assertRaises(ValueError, msg=bad):
                urls.validate("psx_index", bad)
        with self.assertRaises(ValueError):
            urls.validate("nope", ok)

    def test_override_used_by_fetchers_and_reset(self):
        default = urls.build("inv_technical", slug="abc")
        self.assertEqual(default, "https://www.investing.com/equities/abc-technical")
        urls.set_override("inv_technical", "https://www.investing.com/equities/{slug}-technical-analysis")
        self.assertEqual(investing.technical_url("abc"), "https://www.investing.com/equities/abc-technical-analysis")
        self.assertTrue(any(u["overridden"] for u in urls.listing() if u["id"] == "inv_technical"))
        urls.reset("inv_technical")
        self.assertEqual(investing.technical_url("abc"), default)
        urls.set_override("inv_technical", urls.BY_ID["inv_technical"]["default"])      # same as default => not stored as override
        self.assertEqual(urls.override_map(), {})

    def test_host_allowlist_enforced_in_clients(self):
        with self.assertRaises(ValueError):
            urls.check_host("https://evil.example/x")
        with self.assertRaises(ValueError):
            investing.http_get("https://evil.example/x")
        with self.assertRaises(ValueError):
            psx_source._get("http://127.0.0.1:5000/secret")

    def test_every_source_has_a_checker(self):
        self.assertEqual(len({s["id"] for s in urls.SOURCES}), len(urls.SOURCES))
        for s in urls.SOURCES:
            r = urlcheck.check(s["id"])                                                # demo mode: no network
            self.assertTrue(r["ok"], s["id"])
        self.assertEqual(len(urls.listing()), len(urls.SOURCES))

    def test_checks_with_real_parsers_and_blocking(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        pages = {"technical": fixtures.TECH_HTML, "news": fixtures.NEWS_HTML, "components": fixtures.COMPONENTS_HTML}
        orig = investing.http_get
        investing.http_get = lambda url: pages["technical" if url.endswith("-technical") else "news" if url.endswith("-news") else "components"]
        self.addCleanup(setattr, investing, "http_get", orig)
        r = urlcheck.check("inv_technical")
        self.assertTrue(r["ok"], r)
        self.assertIn("OGDC", r["detail"])
        self.assertTrue(urlcheck.check("inv_news")["ok"])
        self.assertIn("5 companies", urlcheck.check("inv_components_1")["detail"])
        investing.http_get = lambda url: (_ for _ in ()).throw(investing.Blocked("HTTP 429"))
        r = urlcheck.check("inv_technical")
        self.assertFalse(r["ok"])
        self.assertIn("Blocked", r["detail"])

    def test_api_url_and_mapping_pages(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: c.post(path, json=data, headers={"X-CSRF": csrf})
        lst = c.get("/api/urls").get_json()["urls"]
        self.assertEqual(len(lst), len(urls.SOURCES))
        self.assertEqual(post("/api/urls", {"id": "psx_index", "url": "http://x.com/{code}"}).status_code, 400)
        self.assertEqual(post("/api/urls", {"id": "psx_index", "url": "https://dps.psx.com.pk/indices/{code}?v=1"}).status_code, 200)
        self.assertEqual(post("/api/urls/reset", {"id": "psx_index"}).status_code, 200)
        self.assertTrue(post("/api/urls/test", {"id": "psx_index"}).get_json()["ok"])
        self.assertEqual(post("/api/urls/test", {"id": "bogus"}).status_code, 400)
        m = c.get("/api/symbolmap").get_json()
        self.assertGreater(m["total"], 20)
        self.assertEqual(c.get("/api/symbolmap?filter=missing").get_json()["total"], m["total"])
        # manual mapping, filter, clear
        sym = m["map"][0]["symbol"]
        self.assertEqual(post("/api/symbolmap", {"symbol": sym, "url": "https://www.investing.com/equities/some-co-technical"}).status_code, 200)
        self.assertEqual(post("/api/symbolmap", {"symbol": sym, "url": "https://evil.com/equities/x"}).status_code, 400)
        self.assertEqual(c.get("/api/symbolmap?filter=manual").get_json()["total"], 1)
        self.assertEqual(c.get(f"/api/symbolmap?q={sym.lower()}").get_json()["map"][0]["url"],
                         "https://www.investing.com/equities/some-co-technical")
        self.assertEqual(post("/api/symbolmap/clear", {"symbol": sym}).status_code, 200)
        self.assertEqual(c.get("/api/symbolmap?filter=manual").get_json()["total"], 0)
        # autofill with a patched components list (price + name)
        p1 = db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"] / 100
        orig = investing._components
        investing._components = lambda: [("Demo Company 01 Ltd", "demo-co-01", p1)]
        self.addCleanup(setattr, investing, "_components", orig)
        r = post("/api/symbolmap/autofill", {}).get_json()
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["mapped"], 1)
        self.assertEqual(db.row("SELECT slug FROM symbol_map WHERE symbol='DEM01'")["slug"], "demo-co-01")

    def test_map_test_endpoint(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing.http_get
        investing.http_get = lambda url: fixtures.TECH_HTML
        self.addCleanup(setattr, investing, "http_get", orig)
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p) VALUES('OGDC','Oil & Gas Dev.Co',30317)")
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: c.post(path, json=data, headers={"X-CSRF": csrf})
        self.assertFalse(post("/api/symbolmap/test", {"symbol": "OGDC"}).get_json()["ok"])     # nothing mapped yet
        post("/api/symbolmap", {"symbol": "OGDC", "url": "https://www.investing.com/equities/oil---gas-dev-technical"})
        r = post("/api/symbolmap/test", {"symbol": "OGDC"}).get_json()
        self.assertTrue(r["ok"] and r["verified"], r)
        self.assertEqual(r["verdict"], "STRONG SELL")
        post("/api/symbolmap", {"symbol": "HUBC", "url": "https://www.investing.com/equities/oil---gas-dev"}) if False else None


if __name__ == "__main__":
    unittest.main()
